# Scraping

## Metrocuadrado listings (`src/metrocuadrado_sweep.py`)

Collects metrocuadrado.com sale listings for Bogotá and the Valle de Aburrá with plain HTTP
requests: no browser, one GitHub Actions job ([metrocuadrado.yml](.github/workflows/metrocuadrado.yml)).

- **Weekly sweep**, in two sessions (Bogotá on Sunday, the Valle de Aburrá on Wednesday): reads the
  search pages for apartments, studios, houses and offices. A search page shows at most about 50
  results and cannot be paged without the site's JavaScript, so larger searches are split by stratum
  and neighbourhood until each slice fits on one page. Time is shared among searches in proportion
  to their size, within a 90-minute budget; coverage per search is logged in
  `data/metrocuadrado/sweeps.csv`.
- **Coordinates** (the other days, 15 minutes): search results carry no position, so each new
  listing's own page is fetched once and its coordinates are stored.

**Not getting blocked.** The site rate-limits (HTTP 429 with Retry-After) and uses a bot-protection
service, so the collector is deliberately slow and stops early rather than push through:

- one request at a time, 3 to 4.5 s apart; robots.txt is read and obeyed;
- on 429/503 it waits as long as asked, doubles its pause, and never goes back below 1.5× the pause
  that was throttled;
- it stops the run, saving what it has, on a 403, a bot-check page, throttling that outlasts three
  attempts, 15 throttled answers, or its request cap (2,000 per sweep, 600 per coordinates run);
- at most one short session a day; a failed step still commits its data.

Keep it that way: do not raise budgets or run long manual jobs to collect faster.

| File | Contents |
|---|---|
| `data/metrocuadrado/listings.csv` | One row per listing ever seen: latest attributes, amenities, first/last seen, coordinates |
| `data/metrocuadrado/sightings/YYYY-MM-DD.csv.gz` | Listings seen in that sweep, with their asking price |
| `data/metrocuadrado/sweeps.csv` | Per sweep and search: the site's total, listings collected, requests |

```bash
pip install requests
python src/metrocuadrado_sweep.py sweep --minutes 90 --cities bogota
python src/metrocuadrado_sweep.py locate --minutes 15
python -m pytest tests   # offline tests
```

Searches use `/apartamento/` and `/apartaestudio/` separately: the combined
`/apartaestudio-apartamento/` path used by the older scrapers only returns one-room units.
