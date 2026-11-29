"""Email each profile its matches that haven't been sent yet. Runs after every poll.

    uv run python -m househunter.digest                    # needs DATABASE_URL, GMAIL_ADDRESS, GMAIL_APP_PASSWORD
    uv run python -m househunter.digest --preview out/     # write the emails as HTML files; send nothing

Logs are public on this repo: log profile ids and counts only, never addresses or criteria.
"""

import argparse
import logging
import os
import smtplib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from pathlib import Path

from househunter import db
from househunter.logs import setup_logging
from househunter.matching import Criteria, eligible_rooms
from househunter.models import Listing
from househunter.trigger import INSTALL_COMMAND

log = logging.getLogger("househunter.digest")

MAX_PER_EMAIL = 40  # keeps the email under Gmail's ~100KB clipping limit; the rest go in the next one
TOKEN_WARNING_DAYS = 14  # warn this long before the GitHub token that starts each poll expires
WALK_M_PER_MIN = 80
DETOUR = 1.3  # streets vs straight line

SOURCE_NAMES = {"rightmove": "Rightmove", "spareroom": "SpareRoom", "zoopla": "Zoopla", "openrent": "OpenRent"}
UNVERIFIED = {
    "en-suite": "en-suite not confirmed",
    "sharers": "number of sharers unknown",
    "bills": "bills not confirmed",
    "bedrooms": "bedrooms unknown",
    "area": "exact location unknown",
    "station": "station distance unknown",
    "commute": "commute time not checked yet",
}


@dataclass
class Item:
    listing: Listing
    unverified: list[str]
    station_name: str | None
    station_m: int | None
    commutes: dict[str, dict] = field(default_factory=dict)  # Destination.key -> {"minutes", "summary"}


def pending(conn, profile_id: int) -> list[Item]:
    rows = conn.execute(
        """select m.unverified, l.* from matches m join listings l on l.id = m.listing_id
           where m.profile_id = %s and m.notified_at is null and m.state = 'new'
           order by m.matched_at, l.price_pcm""",
        (profile_id,),
    )
    rows = list(rows)
    commutes = db.commutes_for(conn, [r["id"] for r in rows])
    return [Item(db.listing_from_row(r), r["unverified"], r["station_name"], r["station_m"], commutes.get(r["id"], {}))
            for r in rows]


def mark_sent(conn, profile_id: int, listing_ids: list[str]) -> None:
    conn.execute("update matches set notified_at = now() where profile_id = %s and listing_id = any(%s)",
                 (profile_id, listing_ids))


# ── Rendering ─────────────────────────────────────────────────────────────

def money(n: int | float) -> str:
    return f"£{round(n):,}"


def what(lst: Listing, c: Criteria) -> str:
    """'Studio flat' / '2 bed flat' / 'Double room, en-suite (£950)'."""
    if lst.kind == "whole":
        size = "Studio" if lst.bedrooms == 0 else f"{lst.bedrooms} bed" if lst.bedrooms else ""
        ptype = (lst.property_type or "").lower()
        if size == "Studio" and "studio" in ptype:
            ptype = ""
        return " ".join(filter(None, [size, ptype])) or "Whole property"
    rooms = eligible_rooms(lst, c)
    if rooms:
        best = min(rooms, key=lambda r: r.price_pcm)
        label = (best.room_type or "").capitalize() + " room" if best.room_type else "Room"
        if best.ensuite:
            label += ", en-suite"
        more = f" · {len(rooms) - 1} more room{'s' if len(rooms) > 2 else ''} fit" if len(rooms) > 1 else ""
        return f"{label} ({money(best.price_pcm)}){more}"
    return "Room, en-suite" if lst.ensuite else "Room"


def price_line(lst: Listing) -> str:
    s = f"{money(lst.price_pcm)} pcm"
    if lst.price_period != "pcm":
        s += f" ({money(lst.price_amount)} {lst.price_period})"
    return s


def station_line(item: Item) -> str | None:
    if item.station_name is None or item.station_m is None:
        return None
    walk = max(1, round(item.station_m * DETOUR / WALK_M_PER_MIN))
    return f"{item.station_name} · {item.station_m}m, ~{walk} min walk"


def commute_lines(item: Item, c: Criteria) -> list[str]:
    """'Work: 32 min by Windrush line, District line' for each of the profile's places with a known time."""
    out = []
    for d in c.commutes:
        info = item.commutes.get(d.key)
        if not info:
            continue
        if info["minutes"] is None:
            out.append(f"{d.label}: no public transport route found")
        else:
            out.append(f"{d.label}: {info['minutes']} min by {info['summary']}")
    return out


def facts(lst: Listing, today: date) -> list[str]:
    out = []
    if lst.kind == "room":
        if lst.max_sharers is not None:
            out.append(f"{lst.max_sharers} sharer{'s' if lst.max_sharers != 1 else ''}")
        if lst.bills_included:
            out.append("bills included")
    if lst.furnished:
        out.append(lst.furnished.lower())
    if lst.available_from:
        out.append("available now" if lst.available_from <= today
                   else f"available {lst.available_from.strftime('%-d %b')}")
    return out


def subject(profile_name: str, items: list[Item]) -> str:
    n = len(items)
    cheapest = min(i.listing.price_pcm for i in items)
    return f"{profile_name}: {n} new match{'es' if n != 1 else ''}, from {money(cheapest)} pcm"


def token_notice(conn, today: date) -> str | None:
    """A footer warning when the token that starts each poll (househunter/trigger.py) expires soon: after that,
    polls and these emails stop with no other sign."""
    expires = db.poll_token_expiry(conn)
    if expires is None or (days := (expires.date() - today).days) > TOKEN_WARNING_DAYS:
        return None
    when = f"expired on {expires:%-d %B}" if days < 0 else f"expires on {expires:%-d %B}"
    return (f"The GitHub token that starts each poll {when}; polling stops then. Make a new token and run: "
            f"{INSTALL_COMMAND}")


def render_text(profile_name: str, items: list[Item], c: Criteria, more: int, today: date,
                notice: str | None = None) -> str:
    lines = [f"{len(items)} new for '{profile_name}'", ""]
    for it in items:
        lst = it.listing
        lines += [f"{price_line(lst)} · {what(lst, c)}", lst.title]
        lines += [x for x in [lst.address, station_line(it)] if x] + commute_lines(it, c)
        extra = facts(lst, today) + [UNVERIFIED.get(u, u) for u in it.unverified]
        if extra:
            lines.append(" · ".join(extra))
        lines += [f"{SOURCE_NAMES.get(lst.source, lst.source)}: {lst.url}", ""]
    if more:
        lines.append(f"{more} more in the next email.")
    if notice:
        lines.append(f"⚠ {notice}")
    return "\n".join(lines)


def render_html(profile_name: str, items: list[Item], c: Criteria, more: int, today: date,
                notice: str | None = None) -> str:
    cards = []
    for it in items:
        lst = it.listing
        img = (f'<a href="{escape(lst.url)}"><img src="{escape(lst.image_url)}" width="160" alt="" '
               f'style="display:block;width:160px;height:120px;object-fit:cover;border-radius:6px"></a>'
               if lst.image_url and lst.image_url.startswith("https://") else "")
        details = [escape(x) for x in [lst.address, station_line(it)] if x]
        details += [f'<b style="color:#1a1a1a;font-weight:600">{escape(x)}</b>' for x in commute_lines(it, c)]
        extra = " · ".join(escape(x) for x in facts(lst, today))
        warn = " · ".join(escape(UNVERIFIED.get(u, u)) for u in it.unverified)
        cards.append(f"""
<tr><td style="padding:12px 0;border-bottom:1px solid #e5e5e5">
 <table role="presentation" cellpadding="0" cellspacing="0"><tr>
  <td valign="top" style="padding-right:14px">{img}</td>
  <td valign="top" style="font:14px/1.45 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1a1a1a">
   <div style="font-size:17px;font-weight:600">{escape(price_line(lst))}</div>
   <div style="font-weight:600">{escape(what(lst, c))}</div>
   <div><a href="{escape(lst.url)}" style="color:#1a56db;text-decoration:none">{escape(lst.title)}</a></div>
   {"".join(f'<div style="color:#555">{d}</div>' for d in details)}
   {f'<div style="color:#555">{extra}</div>' if extra else ""}
   {f'<div style="color:#a15c00">⚠ {warn}</div>' if warn else ""}
   <div style="color:#888;font-size:12px">{escape(SOURCE_NAMES.get(lst.source, lst.source))}</div>
  </td></tr></table>
</td></tr>""")
    footer = f"{more} more in the next email. " if more else ""
    warning = (f'<tr><td style="font:600 14px -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#a15c00;'
               f'padding-top:12px">⚠ {escape(notice)}</td></tr>' if notice else "")
    return f"""<!doctype html><html><body style="margin:0;padding:16px;background:#fff">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px">
<tr><td style="font:600 20px -apple-system,Segoe UI,Helvetica,Arial,sans-serif;padding-bottom:4px">
 {len(items)} new for ‘{escape(profile_name)}’</td></tr>
{"".join(cards)}
{warning}
<tr><td style="font:12px -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#888;padding-top:12px">
 {footer}Walking times are estimates from straight-line distance. Station data: Powered by TfL Open Data.
</td></tr></table></body></html>"""


def build_message(sender: str, to: str, profile_name: str, items: list[Item], c: Criteria, more: int,
                  today: date, notice: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr(("househunter", sender))
    msg["To"] = to
    msg["Subject"] = subject(profile_name, items)
    msg.set_content(render_text(profile_name, items, c, more, today, notice))
    msg.add_alternative(render_html(profile_name, items, c, more, today, notice), subtype="html")
    return msg


# ── Sending ───────────────────────────────────────────────────────────────

def gmail_sender(address: str, app_password: str) -> Callable[[EmailMessage], None]:
    def send(msg: EmailMessage) -> None:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(address, app_password)
            s.send_message(msg)
    return send


def send_digests(conn, sender_address: str, send: Callable[[EmailMessage], None],
                 today: date | None = None, mark: bool = True) -> bool:
    """Returns False if any profile failed. A failed send leaves its matches unsent for next time.
    mark=False (previews) leaves everything unsent."""
    today = today or date.today()
    notice = token_notice(conn, today)
    ok = True
    for p in db.active_profiles(conn):
        items = pending(conn, p["id"])
        if not items:
            continue
        if not p["email"]:
            log.warning("profile %s: %d unsent matches but no email address", p["id"], len(items))
            continue
        batch, more = items[:MAX_PER_EMAIL], max(0, len(items) - MAX_PER_EMAIL)
        msg = build_message(sender_address, p["email"], p["name"], batch, Criteria.from_dict(p["criteria"]),
                            more, today, notice)
        try:
            send(msg)
        except (smtplib.SMTPException, OSError) as e:
            log.error("profile %s: send failed (%s)", p["id"], type(e).__name__)  # message may contain the address
            ok = False
            continue
        if mark:
            mark_sent(conn, p["id"], [i.listing.id for i in batch])
        log.info("profile %s: %s %d, %d left for next time", p["id"], "sent" if mark else "previewed",
                 len(batch), more)
    return ok


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview", type=Path, help="write each email as HTML here instead of sending")
    args = ap.parse_args()
    setup_logging()
    conn = db.connect()

    if args.preview:
        args.preview.mkdir(parents=True, exist_ok=True)

        def write(msg: EmailMessage) -> None:
            path = args.preview / f"digest-{len(list(args.preview.glob('*.html'))) + 1}.html"
            path.write_text(msg.get_body(("html",)).get_content())
            print(f"{msg['Subject']}\n  → {path}")

        send_digests(conn, "preview@example.invalid", write, mark=False)
        return

    sender = os.environ["GMAIL_ADDRESS"]
    ok = send_digests(conn, sender, gmail_sender(sender, os.environ["GMAIL_APP_PASSWORD"]))
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
