"""Synthetic Zoopla and OpenRent alert emails, plus a fake IMAP server, for the alert tests.

The layouts mirror the real alerts' structure (tables, links, headline lines); every listing, street, id,
image and address in here is invented. Postcode districts are real only so geocoding has something to find.
"""

import re
from email.message import EmailMessage
from email.utils import format_datetime
from datetime import datetime, timezone

GMAIL_AUTH = ("mx.google.com; dkim=pass header.i=@{d} header.s=s1 header.b=AbCd; spf=pass (google.com: domain of "
              "bounce@{d} designates 192.0.2.1 as permitted sender) smtp.mailfrom=bounce@{d}; "
              "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from={d}")
SENT = datetime(2026, 11, 27, 9, 30, tzinfo=timezone.utc)


def zoopla_card(id_: str, price: str, headline: str, address: str, reduced: str | None = None,
                href: str | None = None) -> str:
    href = href or f"https://www.zoopla.co.uk/to-rent/details/{id_}/?search_identifier=x&amp;utm_source=alert"
    return f"""
<!------------- PROPERTY LISTING : BEGIN ---------------------->
<tr><td class="noPaddingSidesMobile paddingBottom10" align="left">
  <div class="articleHalf left"><table><tr><td>
    <a target="_blank" href="{href}"><img src="https://lid.zoocdn.com/645/430/{id_}aa11bb22.jpg" width="268"></a>
  </td></tr></table></div>
  <div class="articleHalf right"><table>
    <tr><td><h3 style="margin:0">{price}</h3></td></tr>
    {f'<tr><td><p>{reduced}</p></td></tr>' if reduced else ''}
    <tr><td><p><strong>{headline}</strong><br> <span style="color:#333">{address} </span></p></td></tr>
    <!-- <tr><td><a href="https://www.zoopla.co.uk/to-rent/details/99999999/">View property details</a></td></tr> -->
    <tr><td><a href="{href}" target="_blank">View property details <img src="https://cdn.example/icon.png"></a></td></tr>
  </table></div>
</td></tr>
<tr><td><table><tr>
  <td><img src="https://st.zoocdn.com/zoopla_static_agent_logo_(1).png" width="60"></td>
  <td class="phone-number"><a href="tel:020 0000 0000"> 020 0000 0000</a></td>
</tr></table></td></tr>"""


def zoopla_html(cards: list[str], heading: str = "We have 2 new properties that might be of interest") -> str:
    return f"""<!DOCTYPE html><html><head><style>.x {{ color: #fff; }}</style>
<title>Zoopla</title></head><body><table>
<tr><td><a href="https://www.zoopla.co.uk"><img src="https://st.zoocdn.com/logo.png"></a></td></tr>
<tr><td><h1>{heading}</h1></td></tr>
{''.join(cards)}
<tr><td><a href="https://www.zoopla.co.uk/to-rent/property/example-area/">View all matching properties</a></td></tr>
<tr><td><p>Stay in the know</p><a href="https://mns.tracker.example/click/2/ab12/cd34">Email preferences</a></td></tr>
<tr><td><p>&copy; 2026 Example Ltd, 1 Footer Row, London SE1 9ZZ</p></td></tr>
</table></body></html>"""


ZOOPLA_PLAIN = """
 We have 2 new properties that might be of interest

( https://www.zoopla.co.uk )

View property details ( https://www.zoopla.co.uk )

View all matching properties ( https://www.zoopla.co.uk/to-rent/property/example-area/ )
"""


def openrent_card(id_: str, title: str, href: str | None = None) -> str:
    href = href or f"https://www.openrent.co.uk/{id_}"
    one = f"""
<table class="featured-property-card-{{}}"><tr>
  <td><a href="{href}"><img src="https://imagescdn.openrent.co.uk/listings/5{id_[-4:]}/o_abc.JPG_homepage.JPG" alt="Property"></a></td>
  <td><div><a href="{href}"><span class="link-dark">{title}</span></a></div>
      <div><a href="{href}"><span class="link">View Property &rarr;</span></a></div></td>
</tr></table>"""
    return one.format("desktop") + one.format("mobile")


def openrent_html(cards: list[str]) -> str:
    return f"""<html><body>
<a href="https://www.openrent.co.uk/"><img src="https://staticcdn.openrent.co.uk/images/logos/logo.png"></a>
<p>Hi,</p><p>We have {len(cards)} new properties that match your saved search</p>
<a href="https://www.openrent.co.uk/properties-to-rent/example-area">View All New Properties</a>
{''.join(cards)}
<table><tr><td><strong>Your saved search criteria</strong>
Within <span>3 miles</span> of <span>Example Area, London</span><br>
<span>Price:</span> £1000 - £2500 / month<br><span>Bedrooms:</span> Min 1</td></tr></table>
<a href="https://email.openrent.example/u/eJwLycgsVgCi4pTMvHQFAA">Pause / Stop This Email</a>
<img src="https://email.openrent.example/o/eJwLycgsVgCi4pTMvHQFAA">
</body></html>"""


def openrent_plain(cards: list[tuple[str, str]]) -> str:
    body = "".join(f"Property ( https://www.openrent.co.uk/{i} ){t} ( https://www.openrent.co.uk/{i} )"
                   f"View Property → ( https://www.openrent.co.uk/{i} )" for i, t in cards)
    return (f"Hi,We have {len(cards)} new properties that match your saved search\n\n"
            "View All New Properties ( https://www.openrent.co.uk/properties-to-rent/example-area )"
            f"{body}🔔 Your saved search criteriaWithin 3 miles of Example Area, LondonPrice: £1000 - £2500 / month\n"
            "Kind Regards,\nThe OpenRent Team.")


def mail(sender: str, html: str | None, plain: str | None, subject: str = "New listings: 2 new properties",
         auth: str | None = "default", sent: datetime = SENT) -> bytes:
    msg = EmailMessage()
    domain = sender.rpartition("@")[2]
    if auth == "default":
        auth = GMAIL_AUTH.format(d=re.sub(r"^comms(-\d)?\.", "", domain))
    if auth:
        msg["Authentication-Results"] = auth
    msg["From"] = f"Alerts <{sender}>"
    msg["To"] = "inbox@example.invalid"
    msg["Subject"] = subject
    msg["Date"] = format_datetime(sent)
    msg["Message-ID"] = f"<{abs(hash((sender, subject, html, plain)))}@example.invalid>"
    if plain is not None:
        msg.set_content(plain)
    if html is not None:
        if plain is None:
            msg.set_content(html, subtype="html")
        else:
            msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


def zoopla_mail(cards: list[str], **kw) -> bytes:
    return mail("propertyalerts@comms-2.zoopla.co.uk", zoopla_html(cards), ZOOPLA_PLAIN, **kw)


def openrent_mail(cards: list[tuple[str, str]], **kw) -> bytes:
    return mail("searchalert-donotreply@openrent.co.uk", openrent_html([openrent_card(i, t) for i, t in cards]),
                openrent_plain(cards), subject="New properties found for your search: Example Area", **kw)


class FakeIMAP:
    """Just enough IMAP4 for househunter.alerts, recording every command so tests can check it's read-only."""

    def __init__(self, messages: dict[int, bytes] | None = None, uidvalidity: int = 7, password: str = "pw"):
        self.messages = dict(messages or {})
        self.uidvalidity = uidvalidity
        self.password = password
        self.calls: list[tuple] = []
        self.readonly: bool | None = None
        self.bodies_fetched: list[int] = []  # UIDs whose whole message was fetched

    def __call__(self, host: str) -> "FakeIMAP":  # stands in for imaplib.IMAP4_SSL(host)
        self.calls.append(("connect", host))
        return self

    def login(self, user: str, password: str):
        self.calls.append(("login",))
        if password != self.password:
            raise OSError("[AUTHENTICATIONFAILED] Invalid credentials for " + user)
        return "OK", [b"logged in"]

    def select(self, mailbox: str, readonly: bool = False):
        self.calls.append(("select", mailbox, readonly))
        self.readonly = readonly
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code: str):
        return code, [str(self.uidvalidity).encode()] if code == "UIDVALIDITY" else [None]

    def uid(self, command: str, *args):
        self.calls.append(("uid", command, *args))
        if command == "SEARCH":
            crit = dict(zip(args[::2], args[1::2]))
            lo = int(crit["UID"].split(":")[0])
            needle = crit["FROM"].strip('"').lower()
            hits = [u for u, raw in self.messages.items()
                    if (u >= lo or u == max(self.messages)) and needle in _from(raw)]
            return "OK", [" ".join(map(str, sorted(hits))).encode()]
        if command == "FETCH":
            uid, part = int(args[0]), args[1]
            if part == "(BODY.PEEK[HEADER.FIELDS (FROM)])":
                data = b"".join(re.findall(rb"^From: .*\r?\n", self.messages[uid], re.M)) + b"\r\n"
                return "OK", [(f"1 (UID {uid} BODY[HEADER.FIELDS (FROM)] {{{len(data)}}}".encode(), data), b")"]
            if part != "(BODY.PEEK[])":
                raise AssertionError(f"unexpected FETCH {part}")
            self.bodies_fetched.append(uid)
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(self.messages[uid])}}}".encode(), self.messages[uid]), b")"]
        raise AssertionError(f"unexpected IMAP command {command}")

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", []

    def __getattr__(self, name):  # store, copy, move, expunge, append, ...: never allowed
        raise AssertionError(f"IMAP method {name} must not be used")


def _from(raw: bytes) -> str:
    m = re.search(rb"^From: (.*)$", raw, re.M)
    return m.group(1).decode().lower() if m else ""
