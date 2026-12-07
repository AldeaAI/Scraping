#!/usr/bin/env python
"""Collect every metrocuadrado.com sale listing for the covered cities, without a browser.

The search pages are rendered on the server: one plain HTTP request returns up to about 50
listings with price, areas, rooms, bathrooms, garages, administration fee, stratum, age and
amenities. A page cannot be paged further without the site's JavaScript, so a search with more
results is split into smaller ones (by stratum and neighbourhood) until each fits on one page.
Only the coordinates are missing from search results, so each listing's own page is fetched
once, the first time the listing is seen, and the position is stored.

Commands:
    sweep      read the search pages of every city and type; record what is listed today
    locate     fetch coordinates for listings that have none yet, within a time budget

Data, under data/metrocuadrado/:
    listings.csv               one row per listing ever seen: latest attributes and coordinates
    sightings/YYYY-MM-DD.csv.gz  one row per listing in that day's sweep, with its asking price
    sweeps.csv                 per sweep, city and type: the site's total and how many were collected

Run both with:  python src/metrocuadrado_sweep.py sweep && python src/metrocuadrado_sweep.py locate

Politeness, so the site has no reason to block us: one request at a time, about 3 to 4.5 s apart;
robots.txt is read first and obeyed; "too many requests" answers are waited out (Retry-After)
and slow everything down; a run stops for good, keeping what it collected, at the first sign of a
block (403, a bot-check page, throttling that does not clear) and after a fixed number of requests.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import logging
import random
import re
import sys
import time
import unicodedata
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import requests

BASE_URL = "https://www.metrocuadrado.com"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)

# Search paths. "apartaestudio-apartamento", used by the older scrapers, returns only one-room
# units and studios (1,231 in Medellín against 13,413 for "apartamento" in December 2026), so
# apartments and studios are searched separately.
PROPERTY_TYPES = ["apartamento", "apartaestudio", "casa", "oficina"]
CITIES = [
    "bogota", "medellin", "envigado", "sabaneta", "itagui", "bello",
    "la-estrella", "caldas", "copacabana", "girardota", "barbosa",
]

DELAY_SECONDS = 3.0     # normal pause between requests, plus up to 50% random jitter
MAX_DELAY_SECONDS = 30  # the pause grows up to this while the site answers "too many requests"
RETRIES = 3
MAX_THROTTLED = 15      # stop the run after this many "too many requests" answers
MAX_REQUESTS = {"sweep": 2_000, "locate": 600}  # per run, whatever the time budget

DATA_DIR = Path("data/metrocuadrado")
LISTINGS_FILE = DATA_DIR / "listings.csv"
SIGHTINGS_DIR = DATA_DIR / "sightings"

LISTING_COLUMNS = [
    "id", "property_type", "sale_price", "area", "built_area", "private_area", "rooms", "bathrooms",
    "garages", "admin_fee", "stratum", "built_time", "floor", "city", "zone", "neighborhood",
    "common_neighborhood", "state", "owner_type", "company_id", "approximate_location",
    "amenities", "link", "search_type", "search_city", "first_seen", "last_seen",
    "lat", "lon", "located_on", "locate_attempts",
]
SIGHTING_COLUMNS = ["id", "sale_price", "search_type", "search_city"]

# Amenity flags worth keeping from the "featured" list (value "S" means yes).
AMENITY_KEYS = [
    "ascensor", "conPiscina", "conGimnasio", "porteria", "conVigilancia-cb", "enConjuntoCerrado",
    "conSalonComunal", "conZonasVerdes", "conZonaNinos", "terrazaBalcon", "conVistaPanoramica",
    "conBalcon", "conTerraza", "conChimenea", "conEstudioBiblioteca", "conCuartoServicio",
    "conBanoServicio_o", "banosAuxiliar", "conParqueaderoVisitantes_o", "conGarajeCubierto",
    "conCalefaccion", "cercaTransportePublico", "cercaCentroComercial", "cercaParque",
    "cercaColegioUniversidad", "cercaSupermercado", "cercaAHospitales", "negociarPrecio",
]

log = logging.getLogger("metrocuadrado")


class Blocked(Exception):
    """The site is refusing us: stop the run."""


# Signs of a bot-check page served instead of the real one (the site uses Imperva/Incapsula).
CHALLENGE_MARKERS = ("_Incapsula_Resource", "Incapsula incident", "Request unsuccessful")


@dataclass
class Fetcher:
    """Polite HTTP client.

    One request at a time with a pause between requests. On 429 (too many requests) or 503 it
    waits as long as Retry-After asks (or a minute) and doubles its pause; each success shrinks the
    pause back towards a floor that each throttled answer raises by half. It stops for good (``stopped`` holds the reason, and every
    later ``get`` returns None without a request) on a 403, a bot-check page, throttling that
    outlasts the retries, too many throttled answers in the run, or the run's request cap.
    URLs that robots.txt disallows are skipped.
    """

    session: requests.Session
    max_requests: int = 2_000
    requests_made: int = 0
    throttled: int = 0
    delay: float = DELAY_SECONDS
    # Lowest pause for the rest of the run: raised each time the site throttles, so the run
    # settles just under the site's limit instead of speeding up into it again.
    floor: float = DELAY_SECONDS
    stopped: str | None = None
    robots: urllib.robotparser.RobotFileParser | None = field(default=None, repr=False)
    _last: float = 0.0

    @classmethod
    def create(cls, max_requests: int = 2_000) -> "Fetcher":
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "es-CO,es;q=0.9"})
        fetcher = cls(session, max_requests=max_requests)
        fetcher.load_robots()
        return fetcher

    def load_robots(self) -> None:
        try:
            response = self.session.get(BASE_URL + "/robots.txt", timeout=30)
            self.requests_made += 1
            self._last = time.monotonic()
        except requests.RequestException as error:
            log.warning("Could not read robots.txt (%s); going on with the default pace", error)
            return
        if response.status_code != 200:
            return
        robots = urllib.robotparser.RobotFileParser()
        robots.parse(response.text.splitlines())
        self.robots = robots
        crawl_delay = robots.crawl_delay("*")
        if crawl_delay and float(crawl_delay) > self.delay:
            self.delay = self.floor = float(crawl_delay)
            log.info("robots.txt asks for %s s between requests", crawl_delay)

    def stop(self, reason: str) -> None:
        if not self.stopped:
            self.stopped = reason
            log.error("Stopping the run: %s", reason)

    def get(self, url: str) -> str | None:
        if self.stopped:
            return None
        if self.robots and not self.robots.can_fetch("*", url):
            log.warning("robots.txt disallows %s; skipped", url)
            return None
        for attempt in range(1, RETRIES + 1):
            if self.requests_made >= self.max_requests:
                self.stop(f"request cap of {self.max_requests} reached")
                return None
            wait = self._last + self.delay * (1 + random.random() / 2) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.requests_made += 1
            try:
                response = self.session.get(url, timeout=30)
            except requests.RequestException as error:
                log.warning("Attempt %d for %s failed: %s", attempt, url, error)
                time.sleep(10 * attempt)
                continue
            if response.status_code == 200:
                if any(marker in response.text for marker in CHALLENGE_MARKERS) and "self.__next_f" not in response.text:
                    self.stop(f"bot-check page instead of {url}")
                    return None
                self.delay = max(self.floor, self.delay * 0.97)
                return response.text
            if response.status_code == 404:
                return None
            if response.status_code == 403:
                self.stop(f"403 Forbidden for {url}")
                return None
            if response.status_code in (429, 503):
                self.throttled += 1
                if self.throttled >= MAX_THROTTLED:
                    self.stop(f"{self.throttled} 'too many requests' answers in this run")
                    return None
                self.floor = min(MAX_DELAY_SECONDS, max(self.floor, self.delay * 1.5))
                self.delay = min(MAX_DELAY_SECONDS, self.delay * 2)
                pause = retry_after(response.headers.get("Retry-After"), default=60 * attempt)
                log.warning("Attempt %d for %s returned %d; waiting %.0f s, pause now %.1f s",
                            attempt, url, response.status_code, pause, self.delay)
                time.sleep(pause)
                self._last = time.monotonic()
                if attempt == RETRIES:
                    self.stop(f"still throttled after {RETRIES} attempts for {url}")
                    return None
                continue
            log.warning("Attempt %d for %s returned %d", attempt, url, response.status_code)
            time.sleep(10 * attempt)
        return None


def retry_after(header: str | None, default: float) -> float:
    """Seconds to wait from a Retry-After header given in seconds, capped at 5 minutes."""
    try:
        return min(max(float(header), 1.0), 300.0)
    except (TypeError, ValueError):
        return default


_FLIGHT_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')


def page_data(html: str) -> str:
    """Join the page's embedded Next.js data chunks into one decoded string."""
    return "".join(json.loads(f'"{chunk}"') for chunk in _FLIGHT_CHUNK.findall(html))


def search_results(html: str) -> tuple[list[dict], int]:
    """The listings on a search page and the search's total count."""
    data = page_data(html)
    key = '"initialResults":'
    start = data.find(key)
    if start < 0:
        raise ValueError("No initialResults on the page; the page layout may have changed")
    block, _ = json.JSONDecoder().raw_decode(data[start + len(key):])
    return block.get("results") or [], int(block.get("totalHits") or 0)


def _nombre(value) -> str | None:
    return value.get("nombre") if isinstance(value, dict) else value


def _featured(result: dict) -> dict[str, str]:
    pairs = {}
    for item in result.get("featured") or []:
        key, _, value = item.strip().partition(":")
        pairs[key.strip()] = value.strip()
    return pairs


def _number(value):
    if value in (None, "", "null"):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def listing_row(result: dict, search_type: str, search_city: str) -> dict:
    """Flatten one search result into a listings.csv row (without dates and location)."""
    featured = _featured(result)
    data = result.get("data") or {}
    amenities = [key for key in AMENITY_KEYS if featured.get(key) == "S"]
    return {
        "id": result["midinmueble"],
        "property_type": _nombre(result.get("mtipoinmueble")),
        "sale_price": _number(result.get("mvalorventa")),
        "area": _number(result.get("marea")),
        "built_area": _number(result.get("mareac")),
        "private_area": _number(result.get("areaprivada") or result.get("areaPrivada")),
        "rooms": _number(result.get("mnrocuartos")),
        "bathrooms": _number(result.get("mnrobanos")),
        "garages": _number(result.get("mnrogarajes")),
        "admin_fee": _number(data.get("mvaloradministracion")),
        "stratum": _number(result.get("estrato")),
        "built_time": featured.get("tiempoConstruido"),
        "floor": _number(featured.get("nroPiso")),
        "city": _nombre(result.get("mciudad")),
        "zone": _nombre(result.get("mzona")),
        "neighborhood": result.get("mbarrio"),
        "common_neighborhood": result.get("mnombrecomunbarrio"),
        "state": result.get("mestadoinmueble"),
        "owner_type": result.get("OwnerType"),
        "company_id": result.get("midempresa"),
        "approximate_location": result.get("ubicacionaproximada"),
        "amenities": "|".join(amenities),
        "link": result.get("link"),
        "search_type": search_type,
        "search_city": search_city,
    }


def is_wanted(result: dict) -> bool:
    """Sale listings of existing properties; new-development projects are left out."""
    link = (result.get("link") or "").lower()
    return bool(result.get("midinmueble")) and "/inmueble/" in link and "proyecto" not in link \
        and not result.get("mnombreproyecto")


STRATA = range(1, 7)


def slug(name: str | None) -> str | None:
    """URL form of a neighbourhood name: "Los Balsos No. 1" -> "los-balsos-no-1"."""
    if not name:
        return None
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or None


@dataclass
class Coverage:
    site_total: int = 0
    requests: int = 0
    complete_slices: int = 0
    partial_slices: int = 0


def search_url(search_type: str, city: str, neighborhood: str | None = None, stratum: int | None = None) -> str:
    path = f"{BASE_URL}/{search_type}/venta/{city}/"
    if neighborhood:
        path += f"{neighborhood}/"
    if stratum:
        path += f"estrato-{stratum}/"
    return path


def sweep_search(fetcher: Fetcher, search_type: str, city: str, known_neighborhoods: set[str],
                 deadline: float) -> tuple[list[dict], Coverage] | None:
    """Every listing of one city and type that the site's search pages can show.

    A search page shows at most about 50 results, so a search with more is split: first by
    stratum, then by neighbourhood (names learned from the results themselves), then by both.
    None if the city's first page cannot be read.
    """
    rows: dict[str, dict] = {}
    names: set[str] = set(known_neighborhoods)
    coverage = Coverage()

    def query(neighborhood=None, stratum=None):
        """Fetch one slice; True if the page held every result of the slice."""
        html = fetcher.get(search_url(search_type, city, neighborhood, stratum))
        coverage.requests += 1
        if html is None:
            return None, 0
        results, total = search_results(html)
        for result in results:
            for name in (result.get("mbarrio"), result.get("mnombrecomunbarrio")):
                if slug(name):
                    names.add(slug(name))
            if is_wanted(result):
                rows[result["midinmueble"]] = listing_row(result, search_type, city)
        complete = len(results) >= total
        if complete:
            coverage.complete_slices += 1
        return complete, total

    complete, total = query()
    if complete is None:
        return None
    coverage.site_total = total
    if complete:
        return list(rows.values()), coverage

    # Split by stratum; remember which strata still overflow.
    overflowing = []
    for stratum in STRATA:
        if time.monotonic() >= deadline:
            break
        done, stratum_total = query(stratum=stratum)
        if done is False:
            overflowing.append(stratum)

    # Split by neighbourhood, learning new names as results come in.
    queried: set[str] = set()
    while time.monotonic() < deadline:
        pending = sorted(names - queried)
        if not pending:
            break
        for neighborhood in pending:
            if time.monotonic() >= deadline:
                break
            queried.add(neighborhood)
            done, _ = query(neighborhood=neighborhood)
            if done is False:
                for stratum in overflowing:
                    if time.monotonic() >= deadline:
                        break
                    done_both, _ = query(neighborhood=neighborhood, stratum=stratum)
                    if done_both is False:
                        coverage.partial_slices += 1

    log.info("%s/%s: %d of %d listings (%.0f%%) with %d requests",
             search_type, city, len(rows), coverage.site_total,
             100 * len(rows) / max(coverage.site_total, 1), coverage.requests)
    return list(rows.values()), coverage


def read_listings(path: Path = LISTINGS_FILE) -> dict[str, dict]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as handle:
        return {row["id"]: row for row in csv.DictReader(handle)}


def write_listings(listings: dict[str, dict], path: Path = LISTINGS_FILE) -> None:
    """Rows sorted by id with a fixed column order, so git diffs show only real changes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=LISTING_COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for key in sorted(listings):
            writer.writerow({column: ("" if listings[key].get(column) is None else listings[key].get(column))
                             for column in LISTING_COLUMNS})
    tmp.replace(path)


def merge(listings: dict[str, dict], seen: list[dict], today: str) -> dict[str, dict]:
    """Update stored listings with today's sweep, keeping first_seen and location."""
    for row in seen:
        stored = listings.get(row["id"], {})
        merged = {**stored, **{k: v for k, v in row.items()}}
        merged["first_seen"] = stored.get("first_seen") or today
        merged["last_seen"] = today
        for column in ("lat", "lon", "located_on", "locate_attempts"):
            merged[column] = stored.get(column, "")
        listings[row["id"]] = merged
    return listings


def write_sightings(seen: list[dict], today: str) -> Path:
    SIGHTINGS_DIR.mkdir(parents=True, exist_ok=True)
    path = SIGHTINGS_DIR / f"{today}.csv.gz"
    with gzip.open(path, "wt", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=SIGHTING_COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for row in sorted(seen, key=lambda r: r["id"]):
            writer.writerow(row)
    return path


COVERAGE_FILE = DATA_DIR / "sweeps.csv"
COVERAGE_COLUMNS = ["date", "search_type", "search_city", "site_total", "collected", "requests",
                    "complete_slices", "partial_slices"]


def known_neighborhoods(listings: dict[str, dict], search_type: str, city: str) -> set[str]:
    names = set()
    for row in listings.values():
        if row.get("search_type") == search_type and row.get("search_city") == city:
            for name in (row.get("neighborhood"), row.get("common_neighborhood")):
                if slug(name):
                    names.add(slug(name))
    return names


def append_coverage(records: list[dict]) -> None:
    new_file = not COVERAGE_FILE.exists()
    COVERAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with COVERAGE_FILE.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COVERAGE_COLUMNS, lineterminator="\n")
        if new_file:
            writer.writeheader()
        writer.writerows(records)


def run_sweep(types: list[str], cities: list[str], minutes: float) -> int:
    fetcher = Fetcher.create(max_requests=MAX_REQUESTS["sweep"])
    today = date.today().isoformat()
    stored = read_listings()
    seen: dict[str, dict] = {}
    failed, records = [], []
    searches = [(t, c) for t in types for c in cities]
    started = time.monotonic()
    # Share the time budget in proportion to each search's size; time a search does not use
    # carries over to the next ones.
    sizes = {}
    for search_type, city in searches:
        html = fetcher.get(search_url(search_type, city))
        sizes[(search_type, city)] = search_results(html)[1] if html else None
    known = sorted(size for size in sizes.values() if size is not None)
    fallback = known[len(known) // 2] if known else 1
    sizes = {key: fallback if size is None else size for key, size in sizes.items()}
    total_size = max(sum(sizes.values()), 1)
    budget_left = minutes * 60 - (time.monotonic() - started)
    size_left = total_size
    for search_type, city in searches:
        if fetcher.stopped:
            failed.append(f"{search_type}/{city}")
            continue
        share = sizes[(search_type, city)] / size_left if size_left else 1.0
        slice_start = time.monotonic()
        deadline = slice_start + max(budget_left, 0) * share
        size_left -= sizes[(search_type, city)]
        result = sweep_search(fetcher, search_type, city, known_neighborhoods(stored, search_type, city), deadline)
        budget_left -= time.monotonic() - slice_start
        if result is None:
            failed.append(f"{search_type}/{city}")
            continue
        rows, coverage = result
        for row in rows:
            seen.setdefault(row["id"], row)
        records.append({"date": today, "search_type": search_type, "search_city": city,
                        "site_total": coverage.site_total, "collected": len(rows), "requests": coverage.requests,
                        "complete_slices": coverage.complete_slices, "partial_slices": coverage.partial_slices})
    if not seen:
        log.error("No listings collected; not writing anything%s",
                  f" (stopped: {fetcher.stopped})" if fetcher.stopped else "")
        return 1
    listings = merge(stored, list(seen.values()), today)
    write_listings(listings)
    path = write_sightings(list(seen.values()), today)
    append_coverage(records)
    log.info("Sweep done: %d listings seen, %d stored in total, %d requests (%d throttled) in %.0f min; wrote %s",
             len(seen), len(listings), fetcher.requests_made, fetcher.throttled,
             (time.monotonic() - started) / 60, path)
    if failed:
        log.error("Searches that failed: %s", ", ".join(failed))
    if fetcher.stopped:
        log.error("The run stopped early: %s. Data collected so far was saved.", fetcher.stopped)
        return 1
    # Fail the run only when most searches failed, so one bad city does not lose the rest.
    return 1 if len(failed) > len(searches) // 2 else 0


_COORDINATES = re.compile(r'"coordinates":\{"lon":(-?[\d.]+),"lat":(-?[\d.]+)\}')


def listing_coordinates(html: str) -> tuple[float, float] | None:
    match = _COORDINATES.search(page_data(html))
    if not match:
        return None
    lon, lat = float(match.group(1)), float(match.group(2))
    if abs(lat) < 0.5 and abs(lon) < 0.5:  # the site writes 0,0 when there is no location
        return None
    return lat, lon


MAX_LOCATE_ATTEMPTS = 3


def run_locate(minutes: float, max_listings: int | None) -> int:
    """Fetch coordinates for listings without them, newest first, until the budget runs out."""
    listings = read_listings()
    pending = [row for row in listings.values()
               if not row.get("lat") and int(row.get("locate_attempts") or 0) < MAX_LOCATE_ATTEMPTS]
    pending.sort(key=lambda row: row.get("last_seen", ""), reverse=True)
    if max_listings is not None:
        pending = pending[:max_listings]
    log.info("%d listings need coordinates", len(pending))
    fetcher = Fetcher.create(max_requests=MAX_REQUESTS["locate"])
    deadline = time.monotonic() + minutes * 60
    located = 0
    today = date.today().isoformat()
    for index, row in enumerate(pending):
        if time.monotonic() >= deadline:
            log.info("Time budget reached after %d listings", index)
            break
        html = fetcher.get(BASE_URL + row["link"])
        if fetcher.stopped:
            break  # not the listing's fault: do not count an attempt
        row["locate_attempts"] = int(row.get("locate_attempts") or 0) + 1
        position = listing_coordinates(html) if html else None
        if position:
            row["lat"], row["lon"] = position
            row["located_on"] = today
            located += 1
        if (index + 1) % 200 == 0:
            write_listings(listings)  # keep progress if the job is cancelled
    write_listings(listings)
    remaining = sum(1 for row in listings.values()
                    if not row.get("lat") and int(row.get("locate_attempts") or 0) < MAX_LOCATE_ATTEMPTS)
    log.info("Located %d listings with %d requests; %d still pending", located, fetcher.requests_made, remaining)
    if fetcher.stopped:
        log.error("The run stopped early: %s. Coordinates found so far were saved.", fetcher.stopped)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sweep = commands.add_parser("sweep", help="read every search page")
    sweep.add_argument("--types", nargs="+", default=PROPERTY_TYPES, choices=PROPERTY_TYPES)
    sweep.add_argument("--cities", nargs="+", default=CITIES)
    sweep.add_argument("--minutes", type=float, default=150, help="time budget for the whole sweep")
    locate = commands.add_parser("locate", help="fetch coordinates for new listings")
    locate.add_argument("--minutes", type=float, default=60, help="time budget")
    locate.add_argument("--max-listings", type=int)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "sweep":
        return run_sweep(args.types, args.cities, args.minutes)
    return run_locate(args.minutes, args.max_listings)


if __name__ == "__main__":
    sys.exit(main())
