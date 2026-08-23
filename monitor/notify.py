"""Delivery, behind one interface.

Email is implemented; the interface exists so a second channel can be added
without touching the alert logic. A missing or misconfigured channel degrades
to writing the message to disk — the run still completes and the content is
never lost.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import subprocess
import sys
from abc import ABC, abstractmethod
from datetime import date
from email.message import EmailMessage
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
OUTBOX = ROOT / "output" / "outbox"


class Notifier(ABC):
    name = "notifier"

    @abstractmethod
    def available(self) -> tuple[bool, str]:
        """(is_configured, reason_if_not)."""

    @abstractmethod
    def send(self, subject: str, text: str, html: str | None = None) -> bool:
        """Return True if delivered."""


class FileNotifier(Notifier):
    """Fallback: write to output/outbox so nothing is silently dropped."""

    name = "file"

    def available(self) -> tuple[bool, str]:
        return True, ""

    def send(self, subject: str, text: str, html: str | None = None) -> bool:
        OUTBOX.mkdir(parents=True, exist_ok=True)
        stamp = date.today().isoformat()
        safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in subject)[:60].strip()
        path = OUTBOX / f"{stamp}_{safe or 'message'}.{'html' if html else 'txt'}"
        path.write_text(html or text, encoding="utf-8")
        log.info("notify/file: wrote %s", path)
        return True


#: Namespace used inside the OS credential store.
KEYRING_SERVICE = "ai-signal-monitor:smtp"


def read_stored_password(user: str) -> tuple[str | None, str]:
    """Read the SMTP password from the OS credential store.

    On Windows this is Credential Manager, which encrypts entries against the
    logged-in account. The value never appears in a file, never enters the
    repository, and is not readable by another user on the machine.

    Returns (password, source) so callers can report where it came from.
    """
    try:
        import keyring
    except ImportError:
        return None, "keyring not installed"
    try:
        value = keyring.get_password(KEYRING_SERVICE, user)
    except Exception as exc:  # noqa: BLE001 -- a locked vault must not break the run
        log.warning("notify: credential store unavailable (%s)", exc)
        return None, "credential store unavailable"
    return (value, "OS credential store") if value else (None, "no entry in credential store")


class EmailNotifier(Notifier):
    """SMTP with STARTTLS.

    The password is read from the OS credential store first and only falls back
    to the environment. That ordering is deliberate: a Gmail App Password grants
    IMAP read access to the whole mailbox, not just the ability to send, so
    leaving it in a plaintext .env is a real exposure. Storing it in Credential
    Manager keeps it encrypted and out of the project directory entirely.
    """

    name = "email"

    def __init__(self, env: dict[str, str]):
        self.host = env.get("SMTP_HOST", "smtp.gmail.com")
        self.port = int(env.get("SMTP_PORT", "587") or 587)
        self.user = env.get("SMTP_USER", "")
        self.to = [a.strip() for a in (env.get("ALERT_EMAIL_TO", "") or "").split(",") if a.strip()]
        self.sender = env.get("ALERT_EMAIL_FROM") or self.user

        stored, source = (read_stored_password(self.user) if self.user else (None, "no SMTP_USER"))
        if stored:
            self.password, self.password_source = stored, source
        else:
            # Environment fallback exists for GitHub Actions, where secrets are
            # injected as env vars and there is no OS vault.
            self.password = env.get("SMTP_PASSWORD", "")
            self.password_source = "environment" if self.password else source

    def available(self) -> tuple[bool, str]:
        if not self.user:
            return False, "SMTP_USER not set"
        if not self.to:
            return False, "ALERT_EMAIL_TO not set"
        if not self.password:
            return False, ("no SMTP password found -- run "
                           "`python scripts/set_password.py` to store one securely")
        return True, ""

    def send(self, subject: str, text: str, html: str | None = None) -> bool:
        ok, reason = self.available()
        if not ok:
            log.warning("notify/email: not configured (%s)", reason)
            return False

        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.sender
        message["To"] = ", ".join(self.to)
        message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html")

        try:
            with smtplib.SMTP(self.host, self.port, timeout=45) as server:
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.login(self.user, self.password)
                server.send_message(message)
            log.info("notify/email: sent %r to %s (credential from %s)",
                     subject, ", ".join(self.to), self.password_source)
            return True
        except Exception as exc:  # noqa: BLE001 -- delivery must not break the run
            log.warning("notify/email: send failed (%s: %s)", type(exc).__name__, exc)
            return False


class DesktopNotifier(Notifier):
    """A Windows toast, requiring no account and no credential at all.

    The zero-trust option: nothing leaves the machine, so there is nothing to
    leak. The toast carries the headline and the dashboard holds the detail.
    """

    name = "desktop"

    def available(self) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "desktop notifications are implemented for Windows only"
        return True, ""

    def send(self, subject: str, text: str, html: str | None = None) -> bool:
        ok, reason = self.available()
        if not ok:
            log.info("notify/desktop: unavailable (%s)", reason)
            return False
        # First four lines are the four dimensions; that is the whole point.
        body = "\n".join(line for line in text.splitlines()[2:10] if line.strip())[:220]
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
            " ContentType = WindowsRuntime] > $null;"
            "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
            f"$t.GetElementsByTagName('text')[0].AppendChild($t.CreateTextNode({_ps_quote(subject)}))"
            " > $null;"
            f"$t.GetElementsByTagName('text')[1].AppendChild($t.CreateTextNode({_ps_quote(body)}))"
            " > $null;"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
            "'AI Signal Monitor').Show("
            "[Windows.UI.Notifications.ToastNotification]::new($t));"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, timeout=30, text=True,
            )
            if result.returncode != 0:
                log.info("notify/desktop: toast failed (%s)", (result.stderr or "").strip()[:200])
                return False
            log.info("notify/desktop: toast shown")
            return True
        except Exception as exc:  # noqa: BLE001
            log.info("notify/desktop: unavailable (%s)", exc)
            return False


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def build(env: dict[str, str]) -> list[Notifier]:
    """Whichever channels are configured; the file outbox always.

    Order matters only for logging — every available channel receives the
    message, so a machine with no mail credential still gets the update.
    """
    notifiers: list[Notifier] = []

    email = EmailNotifier(env)
    ok, reason = email.available()
    if ok:
        notifiers.append(email)
    else:
        log.info("notify: email disabled (%s)", reason)

    if (env.get("DESKTOP_NOTIFICATIONS", "1") or "1").lower() not in ("0", "false", "no"):
        desktop = DesktopNotifier()
        if desktop.available()[0]:
            notifiers.append(desktop)

    notifiers.append(FileNotifier())
    return notifiers
