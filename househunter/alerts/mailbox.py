"""Read-only IMAP access to the alerts mailbox, and the checks that a mail really comes from a source.

The folder is opened with EXAMINE (read-only), mail is fetched with BODY.PEEK[] so it stays unread, and no
command that changes the mailbox (STORE, COPY, MOVE, EXPUNGE, APPEND) is ever sent. Only mail from a source's
sender domains is searched, never further back than `lookback_days`.

Errors carry only counts or exception type names: their messages end up in public logs.
"""

import hashlib
import imaplib
import logging
import os
import re
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from email.message import EmailMessage
from email.utils import parseaddr

log = logging.getLogger("househunter.alerts")

_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class AlertsError(Exception):
    """Carries only counts or an exception type name: its message ends up in public logs."""


@dataclass(frozen=True)
class Settings:
    address: str
    password: str
    host: str = "imap.gmail.com"
    folder: str = "INBOX"
    lookback_days: int = 14

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings | None":
        """ALERTS_IMAP_ADDRESS/PASSWORD, else the digest's GMAIL_ADDRESS/APP_PASSWORD. None if neither is set."""
        if env.get("ALERTS_IMAP_ADDRESS"):
            address, password = env["ALERTS_IMAP_ADDRESS"], env.get("ALERTS_IMAP_PASSWORD", "")
        else:
            address, password = env.get("GMAIL_ADDRESS", ""), env.get("GMAIL_APP_PASSWORD", "")
        if not address or not password:
            return None
        days = env.get("ALERTS_LOOKBACK_DAYS") or ""
        if days and not (days.isdigit() and int(days) > 0):
            log.warning("alerts: ALERTS_LOOKBACK_DAYS isn't a positive whole number; using %d", cls.lookback_days)
            days = ""
        return cls(address, password, env.get("ALERTS_IMAP_HOST") or cls.host,
                   env.get("ALERTS_IMAP_FOLDER") or cls.folder, int(days or cls.lookback_days))

    @property
    def key(self) -> str:
        """Names the mailbox in the checkpoint table without storing the address."""
        return hashlib.sha256(f"{self.host}\0{self.address.lower()}\0{self.folder}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Checkpoint:
    uidvalidity: int
    last_uid: int  # highest UID read; later mail always gets a higher one within the same UIDVALIDITY


@dataclass
class Batch:
    uidvalidity: int
    mails: list[tuple[int, bytes]]  # (UID, raw message), oldest first

    @property
    def checkpoint(self) -> Checkpoint | None:
        return Checkpoint(self.uidvalidity, max(uid for uid, _ in self.mails)) if self.mails else None


def imap_connect(host: str) -> imaplib.IMAP4:
    return imaplib.IMAP4_SSL(host, 993, timeout=30)


def read_new(settings: Settings, domains: tuple[str, ...], since: Checkpoint | None,
             connect: Callable[[str], imaplib.IMAP4] = imap_connect, today: date | None = None) -> Batch:
    """Mail from `domains` after the checkpoint (all of the lookback window if the checkpoint is from another
    UIDVALIDITY, or there is none). Raises AlertsError naming only the exception type."""
    try:
        with _session(settings, connect) as imap:
            uidvalidity = _uidvalidity(imap)
            after = since.last_uid if since and since.uidvalidity == uidvalidity else 0
            uids = _search(imap, domains, after, (today or date.today()) - timedelta(days=settings.lookback_days))
            return Batch(uidvalidity, [(uid, _fetch(imap, uid)) for uid in uids])
    except AlertsError:
        raise
    except Exception as e:  # imaplib errors quote server replies (and can echo the login); keep only the type
        raise AlertsError(f"mailbox: {type(e).__name__}") from None


def from_domain(msg: EmailMessage, domains: tuple[str, ...]) -> str | None:
    """The sender's local part ("propertyalerts") if the From address is in one of `domains`, else None."""
    local, _, domain = parseaddr(str(msg.get("From", "")))[1].lower().rpartition("@")
    return local if local and _in_domains(domain, domains) else None


def authenticated(msg: EmailMessage, domains: tuple[str, ...]) -> bool:
    """The receiving server's verdict (the topmost Authentication-Results header, which senders can't place
    above it): DMARC or DKIM passed for one of `domains`."""
    results = msg.get_all("Authentication-Results") or []
    if not results:
        return False
    verdict = str(results[0]).lower()
    checked = re.findall(r"\bdmarc=pass\b[^;]*?\bheader\.from=([\w.-]+)", verdict)
    checked += re.findall(r"\bdkim=pass\b[^;]*?\bheader\.[id]=@?([\w.-]+)", verdict)
    return any(_in_domains(d, domains) for d in checked)


def _in_domains(domain: str, domains: tuple[str, ...]) -> bool:
    domain = domain.lower().rstrip(".")
    return any(domain == d or domain.endswith("." + d) for d in domains)


@contextmanager
def _session(settings: Settings, connect: Callable[[str], imaplib.IMAP4]):
    imap = connect(settings.host)
    try:
        imap.login(settings.address, settings.password)
        status, _ = imap.select(_quote(settings.folder), readonly=True)  # EXAMINE: read-only
        if status != "OK":
            raise AlertsError("mailbox: folder not found")
        yield imap
    finally:
        try:
            imap.logout()
        except Exception:  # already disconnected
            pass


def _search(imap: imaplib.IMAP4, domains: tuple[str, ...], after: int, since: date) -> list[int]:
    day = f"{since.day:02d}-{_MONTHS[since.month - 1]}-{since.year}"  # IMAP dates are English, whatever the locale
    uids: set[int] = set()
    for domain in domains:
        # FROM is a substring match, so subdomains (comms-2.zoopla.co.uk) are found; from_domain narrows it.
        status, data = imap.uid("SEARCH", "UID", f"{after + 1}:*", "SINCE", day, "FROM", _quote(domain))
        if status != "OK":
            raise AlertsError("mailbox: search failed")
        uids |= {int(u) for u in b" ".join(d for d in data if d).split()}
    return sorted(u for u in uids if u > after)  # "n:*" always includes the newest message, even below n


def _uidvalidity(imap: imaplib.IMAP4) -> int:
    _, data = imap.response("UIDVALIDITY")
    if data and data[0]:
        return int(data[0])
    raise AlertsError("mailbox: no UIDVALIDITY")


def _fetch(imap: imaplib.IMAP4, uid: int) -> bytes:
    status, data = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")  # PEEK: doesn't set \Seen
    if status != "OK":
        raise AlertsError("mailbox: fetch failed")
    for item in data:
        if isinstance(item, tuple) and len(item) == 2:
            return item[1]
    raise AlertsError("mailbox: empty fetch")


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
