# Scraping

## Metrocuadrado listings (`src/metrocuadrado_sweep.py`)

Collects metrocuadrado.com sale listings (for now Bogotá and the Valle de Aburrá; another city is one more name in `--cities`) with plain HTTP
requests: no browser, one GitHub Actions job ([metrocuadrado.yml](.github/workflows/metrocuadrado.yml)).

One **30-minute session a day** does all the work:

- **Search pages.** A search page shows at most about 50 results and cannot be paged without the
  site's JavaScript, so a city with more is covered by smaller searches ("slices": by stratum, by
  neighbourhood, and by neighbourhood and stratum where needed). The slices are remembered in
  `slices.csv`; each session reads the ones that are due, oldest first. A slice is read again
  after 14 days (60 if it was empty), so each city is refreshed about every two weeks, and new
  listings appear within that time.
- **Coordinates.** Search results carry no position, so a listing's own page is fetched once for
  its coordinates, but only for a sample: up to 10 listings per neighbourhood (and every listing
  without one). The others take their neighbourhood's position when the data is used. About a
  fifth of each session's requests go to this.

**Not getting blocked.** The site rate-limits (HTTP 429 with Retry-After) and uses a bot-protection
service, so the collector is deliberately slow and stops early rather than push through:

- one request at a time, 3 to 4.5 s apart; robots.txt is read and obeyed;
- on 429/503 it waits as long as asked, doubles its pause, and never goes back below 1.5× the pause
  that was throttled;
- it stops the session, saving what it has, on a 403, a bot-check page, throttling that outlasts
  three attempts, 15 throttled answers, or its cap of 450 requests;
- one session a day, at most 30 minutes; a session that stops early still commits its data.

Keep it that way: do not raise budgets or run long manual jobs to collect faster.

| File | Contents |
|---|---|
| `data/metrocuadrado/listings.csv` | One row per listing ever seen: latest attributes, amenities, first/last seen, coordinates |
| `data/metrocuadrado/sightings/YYYY-MM-DD.csv.gz` | Listings seen that day, with their asking price |
| `data/metrocuadrado/slices.csv` | The plan: every slice, the site's total for it and when it was last read |
| `data/metrocuadrado/sessions.csv` | Per session: requests, throttled answers, slices read and still due, listings seen, new and located |

```bash
pip install requests
python src/metrocuadrado_sweep.py session --minutes 30
python -m pytest tests   # offline tests
```

Searches use `/apartamento/` and `/apartaestudio/` separately: the combined
`/apartaestudio-apartamento/` path used by the older scrapers only returns one-room units.
