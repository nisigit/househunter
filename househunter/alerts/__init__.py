"""Zoopla and OpenRent listings from their saved-search alert emails.

Both sites block GitHub's runners, so the user points alerts at a mailbox and each poll reads the new ones
(read-only; see mailbox.py). A mail counts only if the receiving server says it passed DKIM or DMARC for the
source's domain. Each source keeps a checkpoint (UIDVALIDITY + last UID read) in `alert_checkpoints`, so every
mail is read once. Listings are located by postcode in `enrich` (see househunter/postcodes.py), which
run.poll_source calls for the listings worth a "detail" lookup, and retries on later polls.

Logs are public: only counts, UIDs and exception type names. Never addresses, subjects, senders or URLs.
"""

import email
import imaplib
import logging
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import fields
from datetime import date, datetime, timezone
from email import policy
from email.utils import parsedate_to_datetime
from typing import Protocol

from househunter import db
from househunter.alerts import openrent, zoopla
from househunter.alerts.cards import bodies
from househunter.alerts.mailbox import (AlertsError, Checkpoint, Settings, authenticated, from_domain, imap_connect,
                                        read_new)
from househunter.models import Listing
from househunter.postcodes import Geocoder, Unavailable, full_postcode
from househunter.sources import IsKnown, SourceQuery, outcode_from

__all__ = ["AlertSource", "AlertsError", "DbCheckpoints", "MemoryCheckpoints", "PARSERS", "Settings"]

log = logging.getLogger("househunter.alerts")

# Each has SENDER_DOMAINS, ALERT_SENDER (the alert addresses' local part) and parse(bodies, sent_at).
PARSERS = {"zoopla": zoopla, "openrent": openrent}


class Checkpoints(Protocol):
    def get(self, source: str, mailbox: str) -> Checkpoint | None: ...
    def set(self, source: str, mailbox: str, checkpoint: Checkpoint) -> None: ...


class MemoryCheckpoints:
    """For dry runs (no database): every run looks back the full window."""

    def __init__(self):
        self.saved: dict[tuple[str, str], Checkpoint] = {}

    def get(self, source: str, mailbox: str) -> Checkpoint | None:
        return self.saved.get((source, mailbox))

    def set(self, source: str, mailbox: str, checkpoint: Checkpoint) -> None:
        self.saved[(source, mailbox)] = checkpoint


class DbCheckpoints:
    def __init__(self, conn):
        self.conn = conn

    def get(self, source: str, mailbox: str) -> Checkpoint | None:
        found = db.alert_checkpoint(self.conn, source, mailbox)
        return Checkpoint(*found) if found else None

    def set(self, source: str, mailbox: str, checkpoint: Checkpoint) -> None:
        db.save_alert_checkpoint(self.conn, source, mailbox, checkpoint.uidvalidity, checkpoint.last_uid)


class AlertSource:
    """A source for run.poll_source: `collect` yields the listings in new alert mails, `enrich` locates one.
    After `collect`, `error` describes mail that couldn't be read (counts only), for the run's record."""

    def __init__(self, name: str, settings: Settings, checkpoints: Checkpoints, geocoder: Geocoder,
                 connect: Callable[[str], imaplib.IMAP4] = imap_connect, today: date | None = None,
                 reread: bool = False):
        self.name, self.parser = name, PARSERS[name]
        self.settings, self.checkpoints, self.geocoder = settings, checkpoints, geocoder
        self.connect, self.today = connect, today
        self.reread = reread  # ignore the checkpoint: read the whole lookback window again (after a parser fix)
        self.error: str | None = None

    def collect(self, client, query: SourceQuery, is_known: IsKnown, max_pages: int = 5) -> Iterator[Listing]:
        """Listings from mail that arrived since the last poll; the latest mail wins for each listing. The
        checkpoint moves on only once every listing has been consumed (stored), so a failed run rereads.
        `client`, `query` and `max_pages` are poll_source's scraping knobs, which don't apply to a mailbox."""
        since = None if self.reread else self.checkpoints.get(self.name, self.settings.key)
        batch = read_new(self.settings, self.parser.SENDER_DOMAINS, since, self.connect, self.today)
        stats: Counter[str] = Counter(other=batch.other_senders)
        found: dict[str, Listing] = {}
        for uid, raw in batch.mails:
            for lst in self._listings(uid, raw, stats):
                found[lst.id] = merge(found[lst.id], lst) if lst.id in found else lst
        # Anything that raises from here on (e.g. a database error while the listings are stored) leaves the
        # checkpoint where it was, so the next poll reads the same mail again.
        yield from found.values()
        if batch.checkpoint:
            self.checkpoints.set(self.name, self.settings.key, batch.checkpoint)
        log.info("%s alerts: mails=%d listings=%d skipped_cards=%d other_mail=%d unauthenticated=%d "
                 "unreadable=%d", self.name, len(batch.mails), len(found), stats["skipped"], stats["other"],
                 stats["unauthenticated"], stats["unreadable"])
        if stats["unauthenticated"] or stats["unreadable"]:
            # Moved past, so one bad mail fails one run, not every run; --reread-alerts reads them again.
            self.error = (f"alert mail not read: {stats['unauthenticated']} failed sender checks, "
                          f"{stats['unreadable']} had no listing we could parse")

    def enrich(self, client, lst: Listing) -> Listing:
        """Locate the listing from its postcode. Leaves detail_fetched False if that fails, so a later poll
        retries; never raises, since the caller would log the error's message."""
        try:
            locate(self.geocoder, lst)
            lst.detail_fetched = True
        except Unavailable:
            pass
        except Exception as e:
            log.warning("%s: location lookup failed: %s", lst.id, type(e).__name__)
        return lst

    def _listings(self, uid: int, raw: bytes, stats: Counter) -> list[Listing]:
        domains = self.parser.SENDER_DOMAINS
        try:
            msg = email.message_from_bytes(raw, policy=policy.default)
            sender = from_domain(msg, domains)
            if sender is None:
                stats["other"] += 1
                return []
            if not authenticated(msg, domains):
                stats["unauthenticated"] += 1
                return []
            listings, skipped = self.parser.parse(bodies(msg), _sent_at(msg))
        except Exception as e:  # header text can appear in parse errors: keep only the type
            log.warning("%s alerts: mail uid %d: %s", self.name, uid, type(e).__name__)
            stats["unreadable"] += 1
            return []
        stats["skipped"] += skipped
        if not listings:
            if self.parser.ALERT_SENDER.search(sender):  # an alert we can't read: the layout may have changed
                log.warning("%s alerts: mail uid %d: no listings found", self.name, uid)
                stats["unreadable"] += 1
            else:  # account or marketing mail from the same domain
                stats["other"] += 1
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
    if new.title == "Property" and old.title != "Property":  # the later card had no headline to go on
        new.title, new.kind, new.property_type = old.title, old.kind, old.property_type
    for f in fields(Listing):
        if getattr(new, f.name) in (None, [], {}):
            setattr(new, f.name, getattr(old, f.name))
    if old.listed_at and new.listed_at:
        new.listed_at = min(old.listed_at, new.listed_at)
    new.raw = old.raw | new.raw
    return new


def _sent_at(msg) -> datetime | None:
    """The Date header in UTC ("-0000", which parses as naive, is UTC too), so mails compare safely."""
    try:
        sent = parsedate_to_datetime(str(msg["Date"]))
    except (TypeError, ValueError, IndexError):
        return None
    return sent.replace(tzinfo=timezone.utc) if sent.tzinfo is None else sent.astimezone(timezone.utc)
