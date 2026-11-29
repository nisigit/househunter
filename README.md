# househunter

Personal London rental aggregator: collects new listings from Rightmove and SpareRoom (scraped) and Zoopla and
OpenRent (from their email alerts), stores them in Postgres, and matches them against saved search profiles — price,
bedrooms or room details (en-suite, number of sharers, bills), areas, and distance to the nearest TfL station.

First-time setup (Supabase database, a dedicated Gmail, your search profiles, a first cloud run):
`scripts/setup-wizard.sh`. Edit profiles later with `uv run python scripts/add_profile.py`.

```sh
uv run python -m househunter.run --dry-run --criteria my-criteria.json   # no database, prints matches
DATABASE_URL=postgresql://... uv run python -m househunter.run         # one polling pass
uv run python -m househunter.digest --preview out/                     # render pending emails, send nothing
```

Commute times: give a profile places to travel to (in `scripts/add_profile.py`), each with an optional maximum
journey time. After each poll, TfL Journey Planner times the trip from every match (public transport, arriving by
the chosen time on the next weekday); matches over the limit are dropped, and times show in the email and the app.
Results are cached per listing and place.

Duplicates: the same flat listed on several sites is grouped (`househunter/dedupe.py` has the rules, which only
merge on strong evidence), then emailed once and shown as one card with a link to each site. Shortlisting or hiding
one copy moves them all; "Not the same flat" in the app undoes a wrong merge for good.

GitHub Actions (`poll.yml`) polls twice an hour (at :07 and :37) from 06:00 to 23:59 UTC, then emails each profile its new
matches (up to 40 per email; the rest follow in the next run). GitHub's own `schedule` trigger fired no runs at all, so a
pg_cron job in Supabase starts each poll through GitHub's API instead (`househunter/trigger.py`).

Switching that on is a one-time step (the setup wizard's last stage does the same):

1. Create a fine-grained token at <https://github.com/settings/personal-access-tokens/new>:
   - Token name: `househunter poll trigger`. Resource owner: your account.
   - Expiration: the longest you're comfortable with, e.g. Custom, a year from today.
   - Repository access: **Only select repositories**, then pick `househunter`.
   - Permissions: under Repository permissions, set **Actions** to **Read and write** (Metadata: Read-only is added
     by itself). Nothing else.
   - Generate it and copy it.
2. Run `uv run --env-file .env python -m househunter.trigger install` and paste the token when asked (input is hidden).
   It enables pg_cron and pg_net, stores the token in Supabase Vault, starts one poll to prove the token works (GitHub
   answers 204), then schedules the job. The token never goes in the repo or a log.
3. Put a reminder in your calendar a week before the expiry date it prints. Any digest email sent in the last 14
   days also carries a warning (no new matches means no email, so don't rely on it alone). To replace the token, make a new one, run `install` again, then delete the old one on GitHub. If the new
   token fails its test poll, `install` keeps the old one in place.

`uv run --env-file .env python -m househunter.trigger status` shows the job, its last runs, GitHub's recent answers,
the token's expiry and the last poll. After the next :07 or :37, a healthy trigger shows the job `active`, its latest
run `succeeded`, a recent pg_net response of `204`, and a fresh "last poll started"; the repository's Actions tab shows
a new `poll` run started by `workflow_dispatch`. `uv run --env-file .env python -m househunter.trigger uninstall`
removes the job and the token (revoke the token on GitHub too).

Web app (`web/`, Next.js on Vercel): matches on a map and in a list, with shortlist, hide, enquired and notes.
Locally: put `DATABASE_URL` and `SITE_PASSWORD` in `web/.env.local`, then `cd web && npm install && npm run dev`.
Map tiles: [OpenFreeMap](https://openfreemap.org), © OpenStreetMap contributors.

Tests: `uv run pytest` (database tests need `TEST_DATABASE_URL`; see `tests/test_db.py`).

## Zoopla and OpenRent email alerts

Both sites block GitHub's servers, so househunter reads their saved-search alert emails instead. Each poll
opens the mailbox read-only over IMAP, looks only at mail from `zoopla.co.uk` and `openrent.co.uk` that the
mail server authenticated (DKIM/DMARC), fetches it without marking it read, and never moves, flags or deletes
anything. Each mail is read once (a checkpoint per source in the `alert_checkpoints` table); the first poll
looks back 14 days. Listings get their email's price, bedrooms, type, address and photo; anything missing is
flagged as unconfirmed rather than ruled out. They're located by postcode via [postcodes.io](https://postcodes.io):
alerts usually give only the district (e.g. "E8"), so the pin is the district's centre, and area, station
distance and commute are shown as unconfirmed for those (a listing is dropped only if it's far outside even
allowing for that).

One-time setup (`scripts/setup-wizard.sh` walks you through it):

1. **Mailbox.** By default alerts go to the Gmail that sends your digests (`GMAIL_ADDRESS`,
   `GMAIL_APP_PASSWORD`). IMAP is always on for personal Gmail accounts; if your account still shows an
   "IMAP access" option (Gmail → Settings → See all settings → Forwarding and POP/IMAP), set it to
   "Enable IMAP" and save. Mail must stay in the Inbox: don't archive it or filter it elsewhere before a poll
   has read it (or set the repo secret `ALERTS_IMAP_FOLDER`, e.g. `[Gmail]/All Mail`).
2. **Zoopla.** Sign in at [zoopla.co.uk](https://www.zoopla.co.uk) with the alerts address (register it if
   needed), search **To rent** with your area, price and bedrooms, and on the results page click
   **Create email alert** (top right). Name it, set the frequency to **Instant**, and click
   **Save your search and alert**. Change it later from the bell icon next to the saved search. Keep searches a
   little broad: househunter does the fine filtering.
3. **OpenRent.** Sign in at [openrent.co.uk](https://www.openrent.co.uk) with the alerts address, search for
   your area with your price and bedroom limits, and click the green **Create Email Alert** button on the
   results page. If it asks how often, choose **Instant** (OpenRent may batch alerts to about once a day).
4. **Optional: a separate mailbox.** To keep alerts out of the digest Gmail, add GitHub secrets
   `ALERTS_IMAP_ADDRESS` and `ALERTS_IMAP_PASSWORD` (an app password for Gmail), and point the alerts there
   instead. For another provider, also set the repo secret `ALERTS_IMAP_HOST` (default `imap.gmail.com`).
   The provider must add `Authentication-Results` headers (Gmail, Outlook and Fastmail do), and alerts must
   arrive from the sites directly: mail forwarded from another inbox may fail the sender check.

Locally, `uv run python -m househunter.run --dry-run --sources zoopla openrent` reads the last 14 days of alerts
(same env vars) and prints what matches, without a database. A poll fails visibly if alert mail arrives that
it can't read (unauthenticated, or a layout it doesn't recognise); the log shows counts only. Such mail is
skipped once; after fixing the cause, `python -m househunter.run --reread-alerts` reads the window again
(listings already stored are only refreshed).

Source reachability findings: [`spikes/FINDINGS.md`](spikes/FINDINGS.md).

Station data: `data/stations.json`, built by `scripts/build_stations.py`.
Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016 and
Geomni UK Map data © and database rights 2019.
