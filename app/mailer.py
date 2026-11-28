"""Plain one-off transactional emails (password reset, account-request
notices) - separate from app/legacy/email_service.py, which is built
specifically around the bulk-tailoring results report and shouldn't be
touched (that's vendored, byte-for-byte-identical code). Same SMTP settings,
same connection pattern, just a smaller job.
"""

from __future__ import annotations

import html as html_lib
import imaplib
import logging
import os
import re
import smtplib
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr

import config  # app/legacy/config.py, via the sys.path bridge in app/__init__.py

_log = logging.getLogger("tailorbird.mailer")

# iCloud's SMTP (unlike Gmail's) does NOT automatically file a raw smtplib
# send into "Sent Messages" - that only happens when a real mail client
# (Apple Mail, say) does its own IMAP APPEND after sending. Verified
# directly: sent a real test message, then confirmed via IMAP that the
# Sent Messages count didn't move and the folder's newest message was still
# an older one. _append_to_sent below replicates what a real client does,
# so every email this app sends actually shows up in Sent the same way it
# would from Gmail. Hardcoded to iCloud's IMAP host/port rather than a new
# env var, since IMAP_HOST would only ever differ from SMTP_HOST's provider
# if the SMTP provider itself changed - the two are read from the same
# config.SMTP_HOST today.
_IMAP_HOST = os.environ.get("IMAP_HOST", "imap.mail.me.com")
_IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))
_SENT_FOLDER = os.environ.get("SENT_FOLDER", "Sent Messages")

# Display name shown next to the address in the recipient's inbox/notification
# (e.g. "Tailorbird" instead of the bare "tailorbird@flockara.com") - keyed by
# the same brand used for the signature, so the two always agree.
_DISPLAY_NAMES = {"tailorbird": "Tailorbird", "flockara": "Flockara"}


_SIGNATURES = {
    # Used for anything genuinely about the Tailorbird product itself -
    # password resets, account-request notices - since those are always tied
    # to a Tailorbird account.
    "tailorbird": (
        "\n\n---\n"
        "Tailorbird by Flockara\n"
        "Stitched together with care by Soma Sundar"
    ),
    # Used for anything that's about the umbrella of apps rather than
    # Tailorbird specifically - e.g. main.py's ideas_submit, which can be an
    # idea about any app under flockara.com, not just this one. Signing that
    # reply "Tailorbird" would be the wrong brand for its own content.
    "flockara": (
        "\n\n---\n"
        "Flockara\n"
        "Soma's personal apps, all in one place"
    ),
}


def _signature_block(name: str, suffix: str, tagline: str) -> str:
    """The brand mark as email clients can draw it: the coral rounded tile with
    the dark italic F, built from a table cell rather than an image, so it shows
    even when a client blocks remote images (most do by default). Replaced the
    old needle and flamingo emoji marks when the logo changed (2026-09-21)."""
    sans = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
    by = f' <span style="font-weight: 400; color: #8a93a3;">{suffix}</span>' if suffix else ""
    return f"""\
<div style="margin-top: 28px; padding-top: 16px; border-top: 1px solid #e5e7eb;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse;">
    <tr>
      <td width="30" height="30" align="center" valign="middle" style="width: 30px; height: 30px; \
background-color: #FF7B8E; border-radius: 8px; font-family: Arial, Helvetica, sans-serif; font-size: 18px; \
font-weight: 800; font-style: italic; line-height: 30px; color: #1A0A10; text-align: center;">F</td>
      <td style="padding-left: 10px; font-family: {sans}; font-size: 15px; font-weight: 700; color: #1f2430;">\
{name}{by}</td>
    </tr>
  </table>
  <div style="font-family: Georgia, 'Times New Roman', serif; font-style: italic; font-size: 14px; \
color: #5b6472; margin-top: 8px;">{tagline}</div>
</div>
"""


# HTML alternative of the same signatures, for clients that render it (nearly
# all of them) - the plain-text versions above stay as the fallback for the
# rest. A serif italic for the tagline is the common professional-email-
# signature convention (a personal touch under a plain sans-serif brand
# line), built from web-safe font stacks since email clients can't load
# custom fonts.
_SIGNATURE_HTML = {
    "tailorbird": _signature_block("Tailorbird", "by Flockara", "Stitched together with care by Soma Sundar"),
    "flockara": _signature_block("Flockara", "", "Soma's personal apps, all in one place"),
}

# Appended after the brand signature on every email, regardless of brand -
# Tailorbird and the umbrella-level Flockara emails alike are all, in fact,
# powered by Flockara.
_POWERED_BY = "\n\nPowered by Flockara"
_POWERED_BY_HTML = """\
<div style="text-align: center; margin-top: 18px; font-family: -apple-system, BlinkMacSystemFont, \
'Segoe UI', Helvetica, Arial, sans-serif; font-size: 12px; color: #8a93a3;">
  Powered by <a href="https://flockara.com" style="color: #8a93a3;">Flockara</a>
</div>
"""


def _body_html(body: str) -> str:
    """Plain-text body, HTML-escaped and turned into paragraphs on blank
    lines - kept simple on purpose, since the point of this is a nicer
    signature, not a redesign of every email's content."""
    paragraphs = [p for p in body.split("\n\n") if p.strip()]
    return "".join(
        f'<p style="margin: 0 0 14px;">{_linkify(html_lib.escape(p)).replace(chr(10), "<br>")}</p>'
        for p in paragraphs
    )


# Real anchors for the links in a body (reset, verify, sign in), instead of
# leaving each client's auto-linker to guess where a URL ends. Runs on text that
# is already HTML escaped, and only matches characters escaping leaves alone.
_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$%&*+,;=-]+")


# A link on a line of its own is the email's one action, so the HTML part shows
# it as a button with a plain label instead of a long token URL. The plain text
# part keeps the raw link, which every client can open.
_BUTTON_LABELS = (("/reset", "Choose your password"), ("/verify", "Confirm my email"),
                  ("/set-password", "Choose your password"), ("/signin", "Sign in"),
                  ("/tailorbird/login", "Sign in"))
_BUTTON_STYLE = ("display: inline-block; background-color: #FF6F86; color: #1A0A10; font-weight: 700; "
                 "text-decoration: none; padding: 11px 20px; border-radius: 10px; margin: 4px 0;")


def _button(url: str) -> str | None:
    path = url.split("://", 1)[-1].split("/", 1)[-1]
    for prefix, label in _BUTTON_LABELS:
        if ("/" + path).startswith(prefix) and "token=" in url:
            return f'<a href="{url}" style="{_BUTTON_STYLE}">{label}</a>'
    return None


def _linkify(escaped: str) -> str:
    lines = escaped.split("\n")
    for i, line in enumerate(lines):
        m = _URL_RE.fullmatch(line.strip())
        if m and (button := _button(m.group(0))):
            lines[i] = button
    escaped = "\n".join(lines)
    def repl(m):
        if escaped[max(0, m.start() - 6):m.start()] == 'href="':
            return m.group(0)  # already inside a button made above
        url = m.group(0).rstrip(".,;:")
        tail = m.group(0)[len(url):]
        return f'<a href="{url}" style="color: #D9475F; font-weight: 600;">{url}</a>{tail}'
    return _URL_RE.sub(repl, escaped)


def _html_document(body: str, brand: str) -> str:
    return (
        '<div style="font-family: -apple-system, BlinkMacSystemFont, \'Segoe UI\', Helvetica, Arial, '
        'sans-serif; font-size: 14px; line-height: 1.6; color: #1f2430; max-width: 560px;">'
        f"{_body_html(body)}{_SIGNATURE_HTML[brand]}{_POWERED_BY_HTML}</div>"
    )


def is_configured() -> bool:
    return bool(config.SMTP_HOST and config.SMTP_USER and config.SMTP_PASSWORD)


def _append_to_sent(raw_message: bytes) -> None:
    """Best-effort copy into the IMAP Sent folder - see the module docstring
    above _IMAP_HOST for why this exists. Never allowed to raise: the real
    send has already succeeded by the time this runs, and a failure here
    (a transient IMAP hiccup, say) must never make a delivered email look
    like it failed."""
    if not (config.SMTP_USER and config.SMTP_PASSWORD):
        return
    try:
        imap = imaplib.IMAP4_SSL(_IMAP_HOST, _IMAP_PORT)
        try:
            imap.login(config.SMTP_USER, config.SMTP_PASSWORD)
            # imaplib.append() does NOT quote the mailbox name itself, unlike
            # select() - the unquoted form raises a real "Parse Error" here
            # (verified directly), which this function's own try/except then
            # swallows as a best-effort failure, so leaving this unquoted
            # would have looked like a working feature that silently never
            # actually appended anything.
            imap.append(
                f'"{_SENT_FOLDER}"', r"(\Seen)",
                imaplib.Time2Internaldate(time.time()), raw_message,
            )
        finally:
            imap.logout()
    except Exception:
        pass


def send(to_email: str, subject: str, body: str, reply_to: str | None = None, brand: str = "tailorbird") -> None:
    """Every email sent by the app goes through here, so the signature is
    guaranteed on all of them (reset link, account-request receipt,
    approve/reject notices, and anything added later) without editing each
    call site. Sent as plain text plus an HTML alternative so the signature
    gets real typography in clients that render it, with the plain-text
    version as a fallback for those that don't.

    brand picks which signature to sign with ("tailorbird" default, or
    "flockara" for anything that's about the umbrella of apps rather than
    Tailorbird specifically - see _SIGNATURES above).

    reply_to is for the chatbot's contact form (app/routes.py's help_contact) -
    the email always comes FROM the app's own SMTP address, but hitting
    Reply-To in the mail client replies straight to the visitor who submitted
    the form, not to the app's own noreply-style sender."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((_DISPLAY_NAMES[brand], config.SMTP_FROM))
    msg["To"] = to_email
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body + _SIGNATURES[brand] + _POWERED_BY)
    msg.add_alternative(_html_document(body, brand), subtype="html")

    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as server:
        server.ehlo()
        if config.SMTP_USE_TLS:
            server.starttls()
            server.ehlo()
        server.login(config.SMTP_USER, config.SMTP_PASSWORD)
        server.send_message(msg)
    _append_to_sent(msg.as_bytes())


def send_soon(*args, **kwargs) -> None:
    """Fire-and-forget send() on a daemon thread. The iCloud SMTP handshake
    plus the IMAP append-to-Sent is 1-3s of blocking I/O; running it inline in
    a request handler is what makes "create account", "approve", "reject" and
    the contact forms feel stuck for a beat before the page turns. Every caller
    already treated delivery as best-effort (wrapped in try/except that only
    logs), so losing the synchronous error path costs nothing - failures are
    logged here instead."""
    def _run() -> None:
        try:
            send(*args, **kwargs)
        except Exception:  # noqa: BLE001 - best-effort notification, never surfaced
            _log.exception("background email send failed")
    threading.Thread(target=_run, name="mailer-send", daemon=True).start()
