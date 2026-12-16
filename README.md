# Scraping

## Metrocuadrado listings (`src/metrocuadrado_sweep.py`)

Collects metrocuadrado.com sale listings (for now Bogotá and the Valle de Aburrá; another city is one more name in `--cities`) with plain HTTP
requests: no browser, one GitHub Actions job ([metrocuadrado.yml](.github/workflows/metrocuadrado.yml)).

One **short session a day** does all the work, at a different hour each day (one of six slots,
drawn from the date). The site allows about 120 requests before asking for a long break; the session
then ends and saves what it has, which is normal (the run stays green). A run fails only on signs of
a block (403 or a bot-check page), so a failure email means something needs attention.

- **Search pages.** A search page shows at most about 50 results and cannot be paged without the
  site's JavaScript, so a city with more is covered by smaller searches ("slices": by stratum, by
  neighbourhood, and by neighbourhood and stratum where needed). The slices are remembered in
  `slices.csv`; each session reads the ones that are due, oldest first. A slice is read again
  after 30 days (90 if it was empty): with about 95 slices a day, the whole plan (about 2,900
  slices) is read about once a month, and new listings appear within that time.
- **Coordinates.** Search results carry no position, so a listing's own page is fetched once for
  its coordinates, but only for a sample, spread out first: one listing in every neighbourhood,
  then a second in each, and so on up to 10 (listings without a neighbourhood are each located,
  in the second round). The others take their neighbourhood's position when the data is used.
  One request in five goes to this, mixed with the searches, so every session locates some even
  if it ends early. Before that, each session copies the coordinates the old browser scrapers
  saved in `data/Apartments|Houses|Offices/` for the same listing id, which costs no request.
  Listings the site marks as approximately located (`approximate_location` = S) are not located:
  their page shows a deliberately shifted position.
- **Nearby places.** Every search result lists up to six places near the listing (notaries,
  shops, clinics) with coordinates. Their median is saved for every listing as `poi_lat`,
  `poi_lon`, with `poi_spread_m` (how far the places are from it) and `poi_count`: an approximate
  position for the whole market, at no extra request.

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
