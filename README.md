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

GitHub Actions (`poll.yml`) polls every 30 minutes from 06:00 to 23:59 UTC, then emails each profile its new
matches (up to 40 per email; the rest follow in the next run).

Web app (`web/`, Next.js on Vercel): matches on a map and in a list, with shortlist, hide, enquired and notes.
Locally: put `DATABASE_URL` and `SITE_PASSWORD` in `web/.env.local`, then `cd web && npm install && npm run dev`.
Map tiles: [OpenFreeMap](https://openfreemap.org), © OpenStreetMap contributors.

Tests: `uv run pytest` (database tests need `TEST_DATABASE_URL`; see `tests/test_db.py`).

Source reachability findings: [`spikes/FINDINGS.md`](spikes/FINDINGS.md).

Station data: `data/stations.json`, built by `scripts/build_stations.py`.
Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016 and
Geomni UK Map data © and database rights 2019.
