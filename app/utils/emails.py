from datetime import datetime, timezone
import html
import os
from urllib.parse import quote

import httpx
from dotenv import load_dotenv
from fastapi import BackgroundTasks
from pydantic import EmailStr

load_dotenv()

FRONTEND_URL = os.getenv("FRONTEND_URL", "https://collab-farm-zeta.vercel.app").rstrip("/")
_FRONTEND_BASE_URL = (
    FRONTEND_URL[:-len("/login")] if FRONTEND_URL.endswith("/login") else FRONTEND_URL
)
LOGIN_URL = f"{_FRONTEND_BASE_URL}/login"
BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"

# CollabFarm Email Design Tokens (Base Green Palette)
BRAND_PRIMARY = "#2E7D32"
BRAND_DARK = "#1B5E20"
BRAND_ACCENT = "#43A047"
BRAND_TINT = "#E8F5E9"
BRAND_SOFT_BG = "#F6FAF6"
BRAND_BORDER = "#C8E6C9"
CANVAS_BG = "#F4F7F5"
CARD_BG = "#FFFFFF"
CARD_BORDER = "#E2EAE4"
FOOTER_BG = "#F9FBF9"
TEXT_PRIMARY = "#1F2933"
TEXT_BODY = "#3E4C59"
TEXT_MUTED = "#616E7C"
FONT_STACK = (
    "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, "
    "Helvetica, Arial, sans-serif"
)
MONO_STACK = "'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, Courier, monospace"


def render_email_template(
    *,
    title: str,
    eyebrow: str,
    body_html: str,
    preheader: str = "",
    footer_note: str = "This email was sent automatically by CollabFarm. Please do not reply unless instructed.",
) -> str:
    """Render any CollabFarm email inside the unified branded base layout."""
    safe_title = html.escape(title)
    safe_eyebrow = html.escape(eyebrow.upper())
    safe_preheader = html.escape(preheader or title)
    safe_footer_note = html.escape(footer_note)
    year = datetime.now(timezone.utc).year

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta http-equiv="X-UA-Compatible" content="IE=edge" />
  <title>{safe_title}</title>
</head>
<body style="margin: 0; padding: 0; background-color: {CANVAS_BG}; font-family: {FONT_STACK}; color: {TEXT_BODY}; -webkit-font-smoothing: antialiased;">
  <!-- Hidden preheader text for inbox previews -->
  <div style="display: none; max-height: 0; overflow: hidden; opacity: 0; mso-hide: all; font-size: 1px; line-height: 1px; color: {CANVAS_BG};">
    {safe_preheader}
  </div>

  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color: {CANVAS_BG}; width: 100%; margin: 0; padding: 32px 16px;">
    <tr>
      <td align="center" style="padding: 0;">
        <!-- Main Card Container -->
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width: 600px; width: 100%; background-color: {CARD_BG}; border: 1px solid {CARD_BORDER}; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 16px rgba(27, 94, 32, 0.06);">
          <!-- Top Accent Bar -->
          <tr>
            <td style="height: 5px; background-color: {BRAND_ACCENT}; font-size: 0; line-height: 0;">&nbsp;</td>
          </tr>

          <!-- Branded Header -->
          <tr>
            <td style="background-color: {BRAND_PRIMARY}; padding: 28px 36px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td align="left" valign="middle">
                    <span style="display: inline-block; font-family: {FONT_STACK}; font-size: 22px; font-weight: 700; letter-spacing: -0.3px; color: #FFFFFF;">
                      Collab<span style="color: #C8E6C9;">Farm</span>
                    </span>
                    <div style="margin-top: 4px; font-size: 12px; color: #E8F5E9; letter-spacing: 0.2px;">
                      Agricultural Investment &amp; Cooperative Platform
                    </div>
                  </td>
                  <td align="right" valign="middle">
                    <span style="display: inline-block; background-color: {BRAND_DARK}; color: #E8F5E9; font-size: 11px; font-weight: 600; letter-spacing: 0.8px; padding: 6px 12px; border-radius: 999px; white-space: nowrap;">
                      {safe_eyebrow}
                    </span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Body Content -->
          <tr>
            <td style="padding: 36px 36px 32px 36px; font-family: {FONT_STACK}; font-size: 15px; line-height: 1.65; color: {TEXT_BODY};">
              <h1 style="margin: 0 0 18px 0; font-size: 22px; line-height: 1.3; font-weight: 700; color: {TEXT_PRIMARY}; letter-spacing: -0.2px;">
                {safe_title}
              </h1>
              {body_html}
            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td style="background-color: {FOOTER_BG}; border-top: 1px solid {CARD_BORDER}; padding: 22px 36px; text-align: center; font-family: {FONT_STACK};">
              <p style="margin: 0 0 8px 0; font-size: 12px; line-height: 1.5; color: {TEXT_MUTED};">
                {safe_footer_note}
              </p>
              <p style="margin: 0; font-size: 12px; color: #7B8794;">
                &copy; {year} CollabFarm. All rights reserved.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def _render_cta_button(label: str, href: str) -> str:
    safe_label = html.escape(label)
    safe_href = html.escape(href, quote=True)
    return f"""
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin: 26px 0;">
  <tr>
    <td align="center" bgcolor="{BRAND_PRIMARY}" style="border-radius: 8px; background-color: {BRAND_PRIMARY};">
      <a href="{safe_href}" target="_blank" style="display: inline-block; padding: 13px 26px; font-family: {FONT_STACK}; font-size: 15px; font-weight: 600; color: #FFFFFF; text-decoration: none; border-radius: 8px; border: 1px solid {BRAND_DARK};">
        {safe_label}
      </a>
    </td>
  </tr>
</table>"""


def _render_notice_box(text: str) -> str:
    safe_text = html.escape(text)
    return f"""
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top: 24px; background-color: {BRAND_SOFT_BG}; border: 1px solid {BRAND_BORDER}; border-radius: 8px;">
  <tr>
    <td style="padding: 14px 16px; font-size: 13px; line-height: 1.55; color: {TEXT_MUTED};">
      {safe_text}
    </td>
  </tr>
</table>"""


async def _send_brevo_email(
    email_to: str,
    subject: str,
    html_content: str,
    recipient_name: str | None = None,
    reply_to: str | None = None,
) -> None:
    raw_api_key = os.getenv("BREVO_API_KEY", "")
    api_key = raw_api_key.strip()
    if not api_key:
        raise RuntimeError("BREVO_API_KEY is not configured.")

    sender_email = os.getenv("BREVO_SENDER_EMAIL", "rotneng@gmail.com").strip()
    sender_name = os.getenv("BREVO_SENDER_NAME", "CollabFarm").strip()

    payload = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": str(email_to), **({"name": recipient_name} if recipient_name else {})}],
        "subject": subject,
        "htmlContent": html_content,
    }
    if reply_to:
        payload["replyTo"] = {"email": str(reply_to)}
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            BREVO_API_URL,
            headers={
                "accept": "application/json",
                "api-key": api_key,
                "content-type": "application/json",
            },
            json=payload,
        )
        response.raise_for_status()


async def send_support_request_email(
    topic: str,
    subject: str,
    message: str,
    reply_to: str,
    requester_name: str,
    requester_role: str,
) -> None:
    support_email = (
        os.getenv("COLLABFARM_SUPPORT_EMAIL")
        or os.getenv("SUPPORT_EMAIL")
        or os.getenv("BREVO_SENDER_EMAIL")
        or "rotneng@gmail.com"
    ).strip()

    safe_topic = html.escape(topic)
    safe_subject = html.escape(subject)
    safe_message = html.escape(message).replace("\n", "<br />")
    safe_name = html.escape(requester_name)
    safe_role = html.escape(requester_role.replace("_", " ").title())
    safe_reply_to = html.escape(reply_to)
    mailto_href = f"mailto:{reply_to}?subject={quote(f'Re: {subject}')}"

    body_html = f"""
<p style="margin: 0 0 20px 0;">
  A new support request has been submitted through the CollabFarm platform. Details are below:
</p>

<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color: {BRAND_SOFT_BG}; border: 1px solid {BRAND_BORDER}; border-radius: 8px; margin-bottom: 22px;">
  <tr>
    <td style="padding: 16px 20px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size: 14px; line-height: 1.6;">
        <tr>
          <td style="padding: 5px 12px 5px 0; width: 110px; color: {TEXT_MUTED}; font-weight: 600; vertical-align: top;">Topic</td>
          <td style="padding: 5px 0; color: {TEXT_PRIMARY};">
            <span style="display: inline-block; background-color: {BRAND_TINT}; color: {BRAND_DARK}; font-size: 12px; font-weight: 600; padding: 3px 10px; border-radius: 999px; border: 1px solid {BRAND_BORDER};">
              {safe_topic}
            </span>
          </td>
        </tr>
        <tr>
          <td style="padding: 5px 12px 5px 0; color: {TEXT_MUTED}; font-weight: 600; vertical-align: top;">Subject</td>
          <td style="padding: 5px 0; color: {TEXT_PRIMARY}; font-weight: 600;">{safe_subject}</td>
        </tr>
        <tr>
          <td style="padding: 5px 12px 5px 0; color: {TEXT_MUTED}; font-weight: 600; vertical-align: top;">Requester</td>
          <td style="padding: 5px 0; color: {TEXT_PRIMARY};">{safe_name} <span style="color: {TEXT_MUTED};">({safe_role})</span></td>
        </tr>
        <tr>
          <td style="padding: 5px 12px 5px 0; color: {TEXT_MUTED}; font-weight: 600; vertical-align: top;">Reply To</td>
          <td style="padding: 5px 0;">
            <a href="mailto:{html.escape(reply_to, quote=True)}" style="color: {BRAND_PRIMARY}; text-decoration: none; font-weight: 500;">{safe_reply_to}</a>
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>

<p style="margin: 0 0 8px 0; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.7px; color: {TEXT_MUTED};">
  Message
</p>
<div style="background-color: #FFFFFF; border: 1px solid {CARD_BORDER}; border-left: 4px solid {BRAND_PRIMARY}; border-radius: 6px; padding: 16px 18px; font-size: 14px; line-height: 1.65; color: {TEXT_PRIMARY};">
  {safe_message}
</div>

{_render_cta_button("Reply to Requester", mailto_href)}
"""

    html_content = render_email_template(
        title="New Support Request",
        eyebrow="Support",
        body_html=body_html,
        preheader=f"[{topic}] {subject} from {requester_name}",
        footer_note="You can reply directly to this email to respond to the requester.",
    )

    await _send_brevo_email(
        email_to=support_email,
        subject=f"[CollabFarm Support: {topic}] {subject}",
        html_content=html_content,
        recipient_name="CollabFarm Support",
        reply_to=reply_to,
    )


async def send_welcome_email(
    email_to: EmailStr,
    first_name: str | None = None,
    background_tasks: BackgroundTasks | None = None,
) -> None:
    display_name = html.escape(first_name or str(email_to))

    body_html = f"""
<p style="margin: 0 0 16px 0;">
  Hi <strong style="color: {TEXT_PRIMARY};">{display_name}</strong>,
</p>
<p style="margin: 0 0 18px 0;">
  Thank you for joining <strong>CollabFarm</strong>! We&rsquo;re excited to have you onboard as part of our growing agricultural ecosystem connecting vetted cooperatives, farmers, and investors.
</p>

<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color: {BRAND_SOFT_BG}; border: 1px solid {BRAND_BORDER}; border-radius: 10px; margin: 22px 0;">
  <tr>
    <td style="padding: 20px 22px;">
      <p style="margin: 0 0 12px 0; font-size: 13px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.6px; color: {BRAND_DARK};">
        Getting Started
      </p>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size: 14px; line-height: 1.6; color: {TEXT_BODY};">
        <tr>
          <td style="padding: 4px 10px 4px 0; color: {BRAND_PRIMARY}; font-weight: 700; vertical-align: top;">1.</td>
          <td style="padding: 4px 0;">Verify your email address and complete your profile onboarding.</td>
        </tr>
        <tr>
          <td style="padding: 4px 10px 4px 0; color: {BRAND_PRIMARY}; font-weight: 700; vertical-align: top;">2.</td>
          <td style="padding: 4px 0;">Explore vetted agricultural packages or manage your cooperative&rsquo;s farmers.</td>
        </tr>
        <tr>
          <td style="padding: 4px 10px 4px 0; color: {BRAND_PRIMARY}; font-weight: 700; vertical-align: top;">3.</td>
          <td style="padding: 4px 0;">Track tranche disbursements, farm milestones, and settlements in real time.</td>
        </tr>
      </table>
    </td>
  </tr>
</table>

{_render_cta_button("Go to CollabFarm", LOGIN_URL)}

<p style="margin: 8px 0 0 0; color: {TEXT_BODY};">
  Warm regards,<br />
  <strong style="color: {TEXT_PRIMARY};">The CollabFarm Team</strong>
</p>
"""

    html_content = render_email_template(
        title=f"Welcome to CollabFarm, {first_name or 'there'}!",
        eyebrow="Welcome",
        body_html=body_html,
        preheader="Welcome to CollabFarm — get started with your agricultural portfolio today.",
    )

    if background_tasks is not None:
        background_tasks.add_task(
            _send_brevo_email,
            str(email_to),
            "Welcome to CollabFarm!",
            html_content,
            first_name,
        )
        return

    await _send_brevo_email(
        str(email_to),
        "Welcome to CollabFarm!",
        html_content,
        first_name,
    )


def send_verification_email_background(
    email: str, token: str, background_tasks: BackgroundTasks
) -> None:
    verification_otp = html.escape(token)

    body_html = f"""
<p style="margin: 0 0 16px 0;">
  Thank you for signing up with <strong>CollabFarm</strong>! Enter the 6-digit verification code below to confirm your email address and activate your account:
</p>

<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 26px 0;">
  <tr>
    <td align="center" style="background-color: {BRAND_TINT}; border: 1px solid {BRAND_BORDER}; border-radius: 10px; padding: 24px 20px;">
      <div style="font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 1.2px; color: {BRAND_DARK}; margin-bottom: 10px;">
        Verification Code
      </div>
      <div style="font-family: {MONO_STACK}; font-size: 34px; font-weight: 700; letter-spacing: 10px; color: {BRAND_DARK}; line-height: 1.2; padding-left: 10px;">
        {verification_otp}
      </div>
      <div style="margin-top: 12px; font-size: 12px; color: {TEXT_MUTED};">
        Valid for <strong style="color: {TEXT_PRIMARY};">15 minutes</strong>
      </div>
    </td>
  </tr>
</table>

{_render_notice_box("For your security, never share this code with anyone. If you did not create a CollabFarm account, you can safely ignore this email.")}
"""

    html_content = render_email_template(
        title="Verify Your Email Address",
        eyebrow="Verification",
        body_html=body_html,
        preheader=f"Your CollabFarm verification code is {token}. It expires in 15 minutes.",
    )

    background_tasks.add_task(
        _send_brevo_email,
        email,
        "Verify Your Email - CollabFarm",
        html_content,
    )


def send_reset_email_background(
    email: str, token: str, background_tasks: BackgroundTasks
) -> None:
    reset_link = f"{_FRONTEND_BASE_URL}/reset-password?token={quote(token, safe='')}"
    escaped_token = html.escape(token)
    escaped_reset_link = html.escape(reset_link, quote=True)

    body_html = f"""
<p style="margin: 0 0 16px 0;">
  We received a request to reset the password for your <strong>CollabFarm</strong> account. Click the button below to choose a new password:
</p>

{_render_cta_button("Reset Password", reset_link)}

<p style="margin: 0 0 10px 0; font-size: 13px; color: {TEXT_MUTED};">
  This reset link and token will expire in <strong style="color: {TEXT_PRIMARY};">1 hour</strong>. If you prefer, you can copy and paste the reset token below:
</p>

<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 12px 0 18px 0;">
  <tr>
    <td style="background-color: {BRAND_SOFT_BG}; border: 1px solid {BRAND_BORDER}; border-radius: 8px; padding: 14px 16px;">
      <div style="font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.8px; color: {BRAND_DARK}; margin-bottom: 6px;">
        Reset Token
      </div>
      <div style="font-family: {MONO_STACK}; font-size: 13px; line-height: 1.5; word-break: break-all; color: {TEXT_PRIMARY};">
        {escaped_token}
      </div>
    </td>
  </tr>
</table>

<p style="margin: 0; font-size: 12px; line-height: 1.6; color: {TEXT_MUTED}; word-break: break-all;">
  Button not working? Copy and open this link in your browser:<br />
  <a href="{escaped_reset_link}" style="color: {BRAND_PRIMARY}; text-decoration: underline;">{escaped_reset_link}</a>
</p>

{_render_notice_box("If you did not request a password reset, no action is needed — your account remains secure and your password will not change.")}
"""

    html_content = render_email_template(
        title="Reset Your Password",
        eyebrow="Security",
        body_html=body_html,
        preheader="Reset your CollabFarm password. This link expires in 1 hour.",
    )

    background_tasks.add_task(
        _send_brevo_email,
        email,
        "Password Reset Request - CollabFarm",
        html_content,
    )
