"""Zoopla and OpenRent listings from their saved-search alert emails, read over IMAP.

Both sites block GitHub's runners, so the user points alerts at a mailbox and each poll reads the new ones.
Mailbox access is read-only: the folder is opened with EXAMINE, mail is fetched with BODY.PEEK[] (stays
unread), and nothing is ever flagged, moved or deleted. Only mail from each source's sender domains is
searched, and a message counts only if the receiving server says it passed DKIM or DMARC for that domain.

Each source keeps a checkpoint (UIDVALIDITY + last UID read) in `alert_checkpoints`, so every mail is read
once; the search never looks back further than `lookback_days`. Listings are located by postcode in
`enrich` (see househunter/postcodes.py), which run.poll_source calls for listings worth a "detail" lookup.

Logs are public: only counts, UIDs and exception type names. Never addresses, subjects, senders or URLs.
"""

import email
import hashlib
import imaplib
import logging
import os
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime

from househunter import db
from househunter.alerts import openrent, zoopla
from househunter.alerts.cards import bodies
from househunter.models import Listing
from househunter.postcodes import Geocoder, Unavailable, full_postcode
from househunter.sources import IsKnown, SourceQuery, outcode_from

log = logging.getLogger("househunter.alerts")

PARSERS = {"zoopla": zoopla, "openrent": openrent}  # each has SENDER_DOMAINS and parse(body, sent_at)
NEWSLETTERS = re.compile(r"^(news|newsletter|marketing|offers|info|hello)$", re.I)  # local parts, never alerts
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
        return cls(address, password, env.get("ALERTS_IMAP_HOST") or cls.host,
                   env.get("ALERTS_IMAP_FOLDER") or cls.folder,
                   int(env.get("ALERTS_LOOKBACK_DAYS") or cls.lookback_days))

    @property
    def key(self) -> str:
        """Names the mailbox in the checkpoint table without storing the address."""
        return hashlib.sha256(f"{self.host}\0{self.address.lower()}\0{self.folder}".encode()).hexdigest()[:16]


def imap_connect(host: str) -> imaplib.IMAP4:
    return imaplib.IMAP4_SSL(host, 993, timeout=30)


class MemoryCheckpoints:
    """Checkpoint store for dry runs (no database): every run looks back the full window."""

    def __init__(self):
        self.saved: dict[tuple[str, str], tuple[int, int]] = {}

    def get(self, source: str, mailbox: str) -> tuple[int, int] | None:
        return self.saved.get((source, mailbox))

    def set(self, source: str, mailbox: str, uidvalidity: int, last_uid: int) -> None:
        self.saved[(source, mailbox)] = (uidvalidity, last_uid)


class DbCheckpoints:
    def __init__(self, conn):
        self.conn = conn

    def get(self, source: str, mailbox: str) -> tuple[int, int] | None:
        return db.alert_checkpoint(self.conn, source, mailbox)

    def set(self, source: str, mailbox: str, uidvalidity: int, last_uid: int) -> None:
        db.save_alert_checkpoint(self.conn, source, mailbox, uidvalidity, last_uid)


class AlertSource:
    """A source for run.poll_source: `collect` yields the listings in new alert mails, `enrich` locates one."""

    def __init__(self, name: str, settings: Settings, checkpoints, geocoder: Geocoder,
                 connect: Callable[[str], imaplib.IMAP4] = imap_connect, today: date | None = None):
        self.name, self.parser = name, PARSERS[name]
        self.settings, self.checkpoints, self.geocoder = settings, checkpoints, geocoder
        self.connect, self.today = connect, today

    # ── run.poll_source interface ───────────────────────────────────────────

    def collect(self, client, query: SourceQuery, is_known: IsKnown, max_pages: int = 5) -> Iterator[Listing]:
        """Listings from mail that arrived since the last poll; the latest mail wins for each listing.
        The checkpoint moves on only once every listing has been consumed (stored), so a failed run rereads."""
        stats: Counter[str] = Counter()
        uidvalidity, mails = self._read_new_mail(stats)
        found: dict[str, Listing] = {}
        for uid, raw in mails:
            for lst in self._listings(uid, raw, stats):
                found[lst.id] = merge(found[lst.id], lst) if lst.id in found else lst
        yield from found.values()
        if mails:
            self.checkpoints.set(self.name, self.settings.key, uidvalidity, max(uid for uid, _ in mails))
        log.info("%s alerts: mails=%d listings=%d skipped_cards=%d other_senders=%d unauthenticated=%d "
                 "unreadable=%d", self.name, len(mails), len(found), stats["skipped"], stats["other"],
                 stats["unauthenticated"], stats["unreadable"])
        problems = stats["unauthenticated"] + stats["unreadable"]
        if problems:
            raise AlertsError(f"{problems} alert mail(s) not read: {stats['unauthenticated']} failed sender "
                              f"checks, {stats['unreadable']} had prices but no listing we could parse")

    def enrich(self, client, lst: Listing) -> Listing:
        """Locate the listing from its postcode. Leaves detail_fetched False if postcodes.io is down (retried
        on a later poll); never raises, since the caller would log the error's message."""
        try:
            locate(self.geocoder, lst)
            lst.detail_fetched = True
        except Unavailable:
            pass
        return lst

    # ── internals ───────────────────────────────────────────────────────────

    def _read_new_mail(self, stats: Counter) -> tuple[int, list[tuple[int, bytes]]]:
        try:
            with self._mailbox() as imap:
                uidvalidity = _uidvalidity(imap)
                checkpoint = self.checkpoints.get(self.name, self.settings.key)
                after = checkpoint[1] if checkpoint and checkpoint[0] == uidvalidity else 0
                uids = self._search(imap, after)
                return uidvalidity, [(uid, _fetch(imap, uid)) for uid in uids]
        except AlertsError:
            raise
        except Exception as e:  # imaplib errors quote server replies; keep only the type
            raise AlertsError(f"mailbox: {type(e).__name__}") from None

    @contextmanager
    def _mailbox(self):
        imap = self.connect(self.settings.host)
        try:
            imap.login(self.settings.address, self.settings.password)
            status, _ = imap.select(_quote(self.settings.folder), readonly=True)  # EXAMINE: read-only
            if status != "OK":
                raise AlertsError("mailbox: folder not found")
            yield imap
        finally:
            try:
                imap.logout()
            except Exception:  # already disconnected
                pass

    def _search(self, imap: imaplib.IMAP4, after: int) -> list[int]:
        day = (self.today or date.today()) - timedelta(days=self.settings.lookback_days)
        since = f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"
        uids: set[int] = set()
        for domain in self.parser.SENDER_DOMAINS:
            # FROM is a substring match, so subdomains (comms-2.zoopla.co.uk) are found; _sender_ok narrows it.
            status, data = imap.uid("SEARCH", "UID", f"{after + 1}:*", "SINCE", since, "FROM", _quote(domain))
            if status != "OK":
                raise AlertsError("mailbox: search failed")
            uids |= {int(u) for u in b" ".join(d for d in data if d).split()}
        return sorted(u for u in uids if u > after)  # "n:*" always includes the newest message, even below n

    def _listings(self, uid: int, raw: bytes, stats: Counter) -> list[Listing]:
        msg = email.message_from_bytes(raw, policy=policy.default)
        domains = self.parser.SENDER_DOMAINS
        if not _sender_ok(msg, domains):
            stats["other"] += 1
            return []
        if not authenticated(msg, domains):
            stats["unauthenticated"] += 1
            return []
        try:
            body = bodies(msg)
            listings, skipped = self.parser.parse(body, _sent_at(msg))
        except Exception as e:  # a layout we can't handle shouldn't stop the other mails
            log.warning("%s alerts: mail uid %d: %s", self.name, uid, type(e).__name__)
            stats["unreadable"] += 1
            return []
        stats["skipped"] += skipped
        if not listings and "£" in f"{body.html or ''}{body.plain or ''}":
            log.warning("%s alerts: mail uid %d has prices but no listing links we recognise", self.name, uid)
            stats["unreadable"] += 1
        for lst in listings:
            lst.outcode = lst.outcode or outcode_from(full_postcode(lst.address))
            lst.detail_fetched = lst.outcode is None  # nothing to locate it by
        return listings


def locate(geocoder: Geocoder, lst: Listing) -> None:
    """Full postcode: precise. District only: its centre, marked approximate. Raises Unavailable."""
    if (pc := full_postcode(lst.address)) and (found := geocoder.postcode(pc)):
        lst.lat, lst.lng = found
        lst.location_approx = False
    elif lst.outcode and (found := geocoder.outcode(lst.outcode)):
        lst.lat, lst.lng = found
        lst.location_approx = True


def merge(old: Listing, new: Listing) -> Listing:
    """The same listing in two mails: the later mail's values win, the earlier fills its gaps."""
    for f in fields(Listing):
        if getattr(new, f.name) in (None, [], {}):
            setattr(new, f.name, getattr(old, f.name))
    if old.listed_at and new.listed_at:
        new.listed_at = min(old.listed_at, new.listed_at)
    new.raw = old.raw | new.raw
    return new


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


def _sender_ok(msg: EmailMessage, domains: tuple[str, ...]) -> bool:
    local, _, domain = parseaddr(str(msg.get("From", "")))[1].lower().rpartition("@")
    return bool(local) and _in_domains(domain, domains) and not NEWSLETTERS.match(local)


def _in_domains(domain: str, domains: tuple[str, ...]) -> bool:
    domain = domain.lower().rstrip(".")
    return any(domain == d or domain.endswith("." + d) for d in domains)


def _sent_at(msg: EmailMessage) -> datetime | None:
    try:
        return parsedate_to_datetime(str(msg["Date"]))
    except (TypeError, ValueError, IndexError):
        return None


def _uidvalidity(imap: imaplib.IMAP4) -> int:
    _, data = imap.response("UIDVALIDITY")
    if data and data[0]:
        return int(data[0])
    raise AlertsError("mailbox: no UIDVALIDITY")


def _fetch(imap: imaplib.IMAP4, uid: int) -> bytes:
    status, data = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")  # PEEK: doesn't set \\Seen
    if status != "OK":
        raise AlertsError("mailbox: fetch failed")
    for item in data:
        if isinstance(item, tuple) and len(item) == 2:
            return item[1]
    raise AlertsError("mailbox: empty fetch")


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
