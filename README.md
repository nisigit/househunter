# househunter

Personal London rental aggregator: collects new listings from Rightmove and SpareRoom (more sources via
email alerts later), stores them in Postgres, and matches them against saved search profiles — price,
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
matches (up to 40 per email; the rest follow in the next run).

Web app (`web/`, Next.js on Vercel): matches on a map and in a list, with shortlist, hide, enquired and notes.
Locally: put `DATABASE_URL` and `SITE_PASSWORD` in `web/.env.local`, then `cd web && npm install && npm run dev`.
Map tiles: [OpenFreeMap](https://openfreemap.org), © OpenStreetMap contributors.

Tests: `uv run pytest` (database tests need `TEST_DATABASE_URL`; see `tests/test_db.py`).

Source reachability findings: [`spikes/FINDINGS.md`](spikes/FINDINGS.md).

Station data: `data/stations.json`, built by `scripts/build_stations.py`.
Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016 and
Geomni UK Map data © and database rights 2019.
