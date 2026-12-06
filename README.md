# Scraping

## Metrocuadrado listings (`src/metrocuadrado_sweep.py`)

Collects metrocuadrado.com sale listings for Bogotá and the Valle de Aburrá with plain HTTP
requests: no browser, one GitHub Actions job ([metrocuadrado.yml](.github/workflows/metrocuadrado.yml)).

- **Weekly sweep** (Sunday): reads the search pages of every city for apartments, studios, houses
  and offices. A search page shows at most about 50 results and cannot be paged without the site's
  JavaScript, so larger searches are split by stratum and neighbourhood until each slice fits on one
  page. Time is shared among searches in proportion to their size, within a 2-hour budget; coverage
  per search is logged in `data/metrocuadrado/sweeps.csv`.
- **Coordinates** (daily, 15 minutes): search results carry no position, so each new listing's own
  page is fetched once and its coordinates are stored.

| File | Contents |
|---|---|
| `data/metrocuadrado/listings.csv` | One row per listing ever seen: latest attributes, amenities, first/last seen, coordinates |
| `data/metrocuadrado/sightings/YYYY-MM-DD.csv.gz` | Listings seen in that sweep, with their asking price |
| `data/metrocuadrado/sweeps.csv` | Per sweep and search: the site's total, listings collected, requests |

```bash
pip install requests
python src/metrocuadrado_sweep.py sweep --minutes 120
python src/metrocuadrado_sweep.py locate --minutes 15
python -m pytest tests   # offline tests
```

Searches use `/apartamento/` and `/apartaestudio/` separately: the combined
`/apartaestudio-apartamento/` path used by the older scrapers only returns one-room units.
