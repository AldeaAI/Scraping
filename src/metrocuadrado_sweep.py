#!/usr/bin/env python
"""Collect metrocuadrado.com sale listings for the covered cities, without a browser.

The search pages are rendered on the server: one plain HTTP request returns up to about 50
listings with price, areas, rooms, bathrooms, garages, administration fee, stratum, age and
amenities. A page cannot be paged further without the site's JavaScript, so a city with more
results is covered by smaller searches ("slices": by stratum, by neighbourhood, by both). The
slices are remembered in slices.csv.

Collection runs in one short session a day, at a different hour each day. Each reads the slices
that are due (each slice about once a month, oldest first) and, in one request out of five, fetches
coordinates for a sample of new listings: first one per neighbourhood, then more, up to ten; the
rest take their neighbourhood's position downstream. Coordinates the old browser scrapers saved
for the same listing are copied first, with no request. The site allows about 120 requests before asking for a long
break; the session then ends, which is normal.

Data, under data/metrocuadrado/:
    listings.csv                 one row per listing ever seen: latest attributes, first/last seen, coordinates
    sightings/YYYY-MM-DD.csv.gz  listings seen that day, with their asking price
    slices.csv                   the plan: every slice, its last total and when it was last read
    sessions.csv                 one row per session: requests, slices read, listings seen and located

Run:  python src/metrocuadrado_sweep.py session --minutes 30

Politeness, so the site has no reason to block us: one request at a time, about 3 to 4.5 s apart;
robots.txt is read first and obeyed; "too many requests" answers are waited out (Retry-After)
and slow everything down; a session stops for good, keeping what it collected, at the first sign
of a block (403, a bot-check page, throttling that does not clear) and after a fixed number of
requests.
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
from datetime import date, timedelta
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
# URL names. Where a name is ambiguous the site needs the department: plain "caldas" is the whole
# department of Caldas (Manizales), so the Antioquia municipalities are named explicitly. Search
# pages also show a few listings from neighbouring towns; each row keeps its own "city".
CITIES = [
    "bogota", "medellin", "envigado", "sabaneta", "itagui", "bello",
    "la-estrella", "caldas-antioquia", "copacabana", "girardota", "barbosa-antioquia",
]

DELAY_SECONDS = 3.0     # normal pause between requests, plus up to 50% random jitter
MAX_DELAY_SECONDS = 30  # the pause grows up to this while the site answers "too many requests"
RETRIES = 3
MAX_THROTTLED = 15      # stop the run after this many "too many requests" answers
LONG_WAIT_SECONDS = 60  # a "too many requests" asking for at least this long ends the session
MAX_REQUESTS = {"session": 450}  # per session, whatever the time budget

DATA_DIR = Path("data/metrocuadrado")
LISTINGS_FILE = DATA_DIR / "listings.csv"
SIGHTINGS_DIR = DATA_DIR / "sightings"

LISTING_COLUMNS = [
    "id", "property_type", "sale_price", "area", "built_area", "private_area", "rooms", "bathrooms",
    "garages", "admin_fee", "stratum", "built_time", "floor", "city", "zone", "neighborhood",
    "common_neighborhood", "state", "owner_type", "company_id", "approximate_location",
    "amenities", "link", "search_type", "search_city", "first_seen", "last_seen",
    "lat", "lon", "located_on", "locate_attempts",
    "poi_lat", "poi_lon", "poi_spread_m", "poi_count",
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
    # True when the stop is a sign of a block (403, bot-check page), not the site's usual limit.
    blocked: bool = False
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

    def stop(self, reason: str, blocked: bool = False) -> None:
        if not self.stopped:
            self.stopped = reason
            self.blocked = blocked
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
                    self.stop(f"bot-check page instead of {url}", blocked=True)
                    return None
                self.delay = max(self.floor, self.delay * 0.97)
                return response.text
            if response.status_code == 404:
                return None
            if response.status_code == 403:
                self.stop(f"403 Forbidden for {url}", blocked=True)
                return None
            if response.status_code in (429, 503):
                self.throttled += 1
                if self.throttled >= MAX_THROTTLED:
                    self.stop(f"{self.throttled} 'too many requests' answers in this run")
                    return None
                self.floor = min(MAX_DELAY_SECONDS, max(self.floor, self.delay * 1.5))
                self.delay = min(MAX_DELAY_SECONDS, self.delay * 2)
                pause = retry_after(response.headers.get("Retry-After"), default=60 * attempt)
                if pause >= LONG_WAIT_SECONDS:
                    # The site wants a long break: leave until the next session instead of insisting.
                    self.stop(f"the site asked for a {pause:.0f} s break after {self.requests_made} requests")
                    return None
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


def nearby_places_centre(result: dict) -> dict:
    """Each search result lists up to six places near the listing ("geopoints": notaries, shops,
    clinics) with their coordinates. Their median is an approximate position for every listing,
    at no extra request; ``poi_spread_m`` (median distance of the places to it) says how tight
    it is. Exact coordinates still come from the listing's own page."""
    points = []
    for place in result.get("geopoints") or []:
        try:
            lat, lon = float(place.get("latitude")), float(place.get("longitude"))
        except (TypeError, ValueError):
            continue
        if abs(lat) > 0.5 or abs(lon) > 0.5:
            points.append((lat, lon))
    if not points:
        return {}
    lats, lons = sorted(p[0] for p in points), sorted(p[1] for p in points)
    mid = len(points) // 2
    lat = lats[mid] if len(points) % 2 else (lats[mid - 1] + lats[mid]) / 2
    lon = lons[mid] if len(points) % 2 else (lons[mid - 1] + lons[mid]) / 2
    distances = sorted(((p[0] - lat) * 111_000) ** 2 + ((p[1] - lon) * 110_500) ** 2 for p in points)
    spread = distances[len(distances) // 2] ** 0.5
    return {"poi_lat": round(lat, 6), "poi_lon": round(lon, 6), "poi_spread_m": round(spread),
            "poi_count": len(points)}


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
        **nearby_places_centre(result),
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


def search_url(search_type: str, city: str, neighborhood: str | None = None, stratum: int | None = None) -> str:
    path = f"{BASE_URL}/{search_type}/venta/{city}/"
    if neighborhood:
        path += f"{neighborhood}/"
    if stratum:
        path += f"estrato-{stratum}/"
    return path


# ---- The plan: the small searches ("slices") that together cover each city and type.
#
# A search page shows at most about 50 results. A city whose search has more is covered by
# smaller searches: by stratum, by neighbourhood, and by neighbourhood and stratum where a
# neighbourhood alone still overflows. The plan remembers every slice, so a session goes straight
# to the slices that are due instead of rediscovering how to split each city.

SLICES_FILE = DATA_DIR / "slices.csv"
SESSIONS_FILE = DATA_DIR / "sessions.csv"
SLICE_COLUMNS = ["search_type", "city", "neighborhood", "stratum", "kind", "site_total", "shown",
                 "last_read", "expanded"]
SESSION_COLUMNS = ["date", "minutes", "requests", "throttled", "slices_read", "slices_due_left",
                   "listings_seen", "new_listings", "located", "stopped"]
KIND_ORDER = {"root": 0, "stratum": 1, "barrio": 2, "barrio_stratum": 3}

# The site allows about 120 requests a session before asking for a long break, so one daily
# session reads about 95 slices: the whole plan (about 2,900 slices) in about a month.
REFRESH_DAYS = 30         # a slice is read again after this many days
EMPTY_REFRESH_DAYS = 90   # ... or this many, if it had no results
LOCATE_EVERY = 5          # one request in this many fetches coordinates, so every session locates some
LOCATE_PER_NEIGHBORHOOD = 10  # listings located per neighbourhood; the rest take its position


def slice_key(row: dict) -> tuple:
    return (row["search_type"], row["city"], row.get("neighborhood") or "", str(row.get("stratum") or ""))


def new_slice(search_type: str, city: str, neighborhood: str = "", stratum: int | str = "") -> dict:
    if neighborhood and stratum:
        kind = "barrio_stratum"
    elif neighborhood:
        kind = "barrio"
    elif stratum:
        kind = "stratum"
    else:
        kind = "root"
    return {"search_type": search_type, "city": city, "neighborhood": neighborhood, "stratum": str(stratum or ""),
            "kind": kind, "site_total": "", "shown": "", "last_read": "", "expanded": "0"}


def read_slices(path: Path = SLICES_FILE) -> dict[tuple, dict]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as handle:
        return {slice_key(row): row for row in csv.DictReader(handle)}


def write_slices(slices: dict[tuple, dict], path: Path = SLICES_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=SLICE_COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for key in sorted(slices):
            writer.writerow(slices[key])
    tmp.replace(path)


def due_date(row: dict) -> str:
    """When a slice should be read next ("" = never read, so now)."""
    if not row.get("last_read"):
        return ""
    days = EMPTY_REFRESH_DAYS if str(row.get("site_total")) == "0" else REFRESH_DAYS
    return (date.fromisoformat(row["last_read"]) + timedelta(days=days)).isoformat()


def due_slices(slices: dict[tuple, dict], types: list[str], cities: list[str], today: str) -> list[dict]:
    """Slices to read now, most overdue first; parents before children on the same date."""
    due = [row for row in slices.values()
           if row["search_type"] in types and row["city"] in cities and due_date(row) <= today]
    return sorted(due, key=lambda row: (due_date(row), KIND_ORDER[row["kind"]], slice_key(row)))


def overflowing_root(slices: dict[tuple, dict], search_type: str, city: str) -> bool:
    root = slices.get((search_type, city, "", ""))
    return bool(root) and root.get("expanded") == "1"


def add_slice(slices: dict[tuple, dict], row: dict) -> bool:
    key = slice_key(row)
    if key in slices:
        return False
    slices[key] = row
    return True


def neighborhood_strata(listings: dict[str, dict], search_type: str, city: str, neighborhood: str) -> set[int]:
    strata = set()
    for row in listings.values():
        if row.get("search_type") == search_type and row.get("search_city") == city and \
                neighborhood in (slug(row.get("neighborhood")), slug(row.get("common_neighborhood"))):
            stratum = _number(row.get("stratum"))
            if isinstance(stratum, int) and 1 <= stratum <= 6:
                strata.add(stratum)
    return strata


def expand(slices: dict[tuple, dict], row: dict, listings: dict[str, dict]) -> int:
    """Add the smaller slices that cover an overflowing one; how many were new."""
    search_type, city = row["search_type"], row["city"]
    added = 0
    if row["kind"] == "root":
        for stratum in STRATA:
            added += add_slice(slices, new_slice(search_type, city, stratum=stratum))
        names = set()
        for listing in listings.values():
            if listing.get("search_type") == search_type and listing.get("search_city") == city:
                names |= {slug(listing.get("neighborhood")), slug(listing.get("common_neighborhood"))}
        for name in sorted(n for n in names if n):
            added += add_slice(slices, new_slice(search_type, city, name))
    elif row["kind"] == "barrio":
        strata = neighborhood_strata(listings, search_type, city, row["neighborhood"]) or set(STRATA)
        for stratum in sorted(strata):
            added += add_slice(slices, new_slice(search_type, city, row["neighborhood"], stratum))
    # Overflowing strata are covered by the neighbourhood slices; a neighbourhood and stratum that
    # still overflows cannot be split further and stays partial.
    row["expanded"] = "1"
    return added


def read_slice(fetcher: Fetcher, slices: dict[tuple, dict], row: dict, listings: dict[str, dict],
               seen: dict[str, dict], today: str) -> bool:
    """Read one slice: keep its listings, learn neighbourhood names, split it if it overflows.
    False if the page could not be read."""
    stratum = int(row["stratum"]) if row.get("stratum") else None
    html = fetcher.get(search_url(row["search_type"], row["city"], row.get("neighborhood") or None, stratum))
    if html is None:
        if fetcher.stopped:
            return False
        # 404: the slug or combination does not exist (any more). Read again much later.
        row.update(site_total="0", shown="0", last_read=today)
        return True
    results, total = search_results(html)
    row.update(site_total=str(total), shown=str(len(results)), last_read=today)
    for result in results:
        if is_wanted(result):
            listing = listing_row(result, row["search_type"], row["city"])
            seen[listing["id"]] = listing
            listings.setdefault(listing["id"], {})  # so expand() sees names learned today
            listings[listing["id"]] = {**listings[listing["id"]], **listing}
    if len(results) < total and row.get("expanded") != "1":
        expand(slices, row, listings)
    # Names learned on any page of a city whose root overflows become slices of their own.
    if overflowing_root(slices, row["search_type"], row["city"]):
        for result in results:
            for name in (result.get("mbarrio"), result.get("mnombrecomunbarrio")):
                if slug(name):
                    add_slice(slices, new_slice(row["search_type"], row["city"], slug(name)))
    return True


def to_locate(listings: dict[str, dict], cities: list[str]) -> list[dict]:
    """Listings to fetch coordinates for, one round at a time: first one listing in every
    neighbourhood that has none located, then a second in each, and so on up to
    LOCATE_PER_NEIGHBORHOOD (the rest take the neighbourhood's position). One located listing is
    enough to place a neighbourhood on the map, so spreading the few daily requests widely comes
    first. Listings without a neighbourhood have no position to borrow and are each located, in
    the second round. Listings the site marks as approximately located are skipped: their page
    shows a deliberately shifted position. Newest first within a round."""
    located: dict[tuple, int] = {}
    for row in listings.values():
        if row.get("lat"):
            key = (row.get("search_city"), slug(row.get("neighborhood")))
            located[key] = located.get(key, 0) + 1
    pending = [row for row in listings.values()
               if not row.get("lat") and row.get("search_city") in cities and row.get("link")
               and int(row.get("locate_attempts") or 0) < MAX_LOCATE_ATTEMPTS
               and row.get("approximate_location") != "S"]  # the site offsets these on purpose
    pending.sort(key=lambda row: (row.get("last_seen") or "", row["id"]), reverse=True)
    ranked = []
    for row in pending:
        key = (row.get("search_city"), slug(row.get("neighborhood")))
        if not key[1]:
            ranked.append((1, len(ranked), row))
            continue
        if located.get(key, 0) >= LOCATE_PER_NEIGHBORHOOD:
            continue
        ranked.append((located.get(key, 0), len(ranked), row))  # its round: located so far, plus planned
        located[key] = located.get(key, 0) + 1
    return [row for _, _, row in sorted(ranked, key=lambda item: item[:2])]


OLD_SCRAPER_DIRS = [Path("data/Apartments"), Path("data/Houses"), Path("data/Offices")]
_OLD_COORDINATES = re.compile(r"'lon': (-?[\d.]+), 'lat': (-?[\d.]+)")


def old_scraper_coordinates(dirs: list[Path] = OLD_SCRAPER_DIRS) -> dict[str, tuple[str, str, str]]:
    """Coordinates the old browser scrapers saved (data/<Type>/listings_data_m2_*.csv), by listing
    id: (lat, lon, date). The same listing id is the same listing, so these need no request."""
    found: dict[str, tuple[str, str, str]] = {}
    for directory in dirs:
        for path in sorted(directory.glob("listings_data_m2_*.csv")):
            try:
                with path.open(newline="", encoding="utf-8") as handle:
                    for row in csv.DictReader(handle):
                        match = _OLD_COORDINATES.search(row.get("coordinates") or "")
                        listing_id = row.get("propertyId")
                        if not match or not listing_id:
                            continue
                        lon, lat = float(match.group(1)), float(match.group(2))
                        if abs(lat) < 0.5 and abs(lon) < 0.5:
                            continue
                        found[listing_id] = (match.group(2), match.group(1), row.get("Extraction Date") or "")
            except (OSError, UnicodeDecodeError, csv.Error) as error:
                log.warning("Skipped %s: %s", path, error)
    return found


def fill_from_old_scrapers(listings: dict[str, dict], dirs: list[Path] = OLD_SCRAPER_DIRS) -> int:
    """Give listings without coordinates the ones the old scrapers saved for the same id."""
    old = old_scraper_coordinates(dirs)
    filled = 0
    for key, row in listings.items():
        if not row.get("lat") and key in old:
            row["lat"], row["lon"], row["located_on"] = old[key]
            filled += 1
    return filled


def append_session(record: dict) -> None:
    new_file = not SESSIONS_FILE.exists()
    SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with SESSIONS_FILE.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=SESSION_COLUMNS, lineterminator="\n")
        if new_file:
            writer.writeheader()
        writer.writerow(record)


def run_session(types: list[str], cities: list[str], minutes: float, max_requests: int | None = None) -> int:
    """One short session: read the slices that are due (oldest first) and fetch coordinates for a
    sample of new listings, within the time budget and the request cap. Returns 1 only on signs
    of a block; stopping at the site's request limit is a normal end."""
    today = date.today().isoformat()
    cap = max_requests or MAX_REQUESTS["session"]
    fetcher = Fetcher.create(max_requests=cap)
    started = time.monotonic()
    deadline = started + minutes * 60
    listings = read_listings()
    filled = fill_from_old_scrapers(listings)
    if filled:
        log.info("%d listings located from the old scrapers' files", filled)
    known_before = set(listings)
    slices = read_slices()
    for search_type in types:
        for city in cities:
            add_slice(slices, new_slice(search_type, city))

    # Search pages, oldest due first, with one coordinates request in every LOCATE_EVERY. The
    # session ends when nothing is left, at the time budget, at the cap, or when the site says so.
    pending = to_locate(listings, cities)
    found: dict[str, dict] = {}  # coordinates results, applied after the merge
    seen: dict[str, dict] = {}
    read = 0
    while not fetcher.stopped and fetcher.requests_made < cap and time.monotonic() < deadline:
        due = due_slices(slices, types, cities, today)
        if not due and not pending:
            pending = [row for row in to_locate(listings, cities) if row["id"] not in found]
            if not pending:
                break
        locate_turn = not due or fetcher.requests_made % LOCATE_EVERY == LOCATE_EVERY - 1
        if locate_turn and not pending:
            # Listings found earlier in this session can be located too.
            pending = [row for row in to_locate(listings, cities) if row["id"] not in found]
        if pending and locate_turn:
            row = pending.pop(0)
            html = fetcher.get(BASE_URL + row["link"])
            if fetcher.stopped:
                break  # not the listing's fault: do not count an attempt
            update = {"locate_attempts": int(row.get("locate_attempts") or 0) + 1}
            position = listing_coordinates(html) if html else None
            if position:
                update.update(lat=position[0], lon=position[1], located_on=today)
            found[row["id"]] = update
            listings.get(row["id"], {}).update(update)  # counts toward its neighbourhood's sample now
        elif read_slice(fetcher, slices, due[0], listings, seen, today):
            read += 1
    left = len(due_slices(slices, types, cities, today))

    # The search rows were folded into ``listings`` as they came; merge sets the dates.
    stored = {key: value for key, value in listings.items() if key in known_before}
    listings = merge(stored, list(seen.values()), today)
    for key, update in found.items():
        if key in listings:
            listings[key].update(update)
    located = sum(1 for update in found.values() if "lat" in update)

    write_listings(listings)
    write_slices(slices)
    if seen:
        write_sightings(list(seen.values()), today)
    append_session({"date": today, "minutes": round((time.monotonic() - started) / 60, 1),
                    "requests": fetcher.requests_made, "throttled": fetcher.throttled, "slices_read": read,
                    "slices_due_left": left, "listings_seen": len(seen),
                    "new_listings": len(set(seen) - known_before), "located": located,
                    "stopped": fetcher.stopped or ""})
    log.info("Session done: %d slices read (%d still due), %d listings seen (%d new), %d located, "
             "%d requests (%d throttled) in %.0f min", read, left, len(seen), len(set(seen) - known_before),
             located, fetcher.requests_made, fetcher.throttled, (time.monotonic() - started) / 60)
    if fetcher.blocked:
        log.error("Possible block: %s. The session stopped; what it collected was saved.", fetcher.stopped)
        return 1
    if fetcher.stopped:
        # The site's usual limit: a normal end, not a failure.
        log.warning("The session ended early: %s. What it collected was saved.", fetcher.stopped)
    return 0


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
    """Listings seen today, merged with any earlier session of the same day."""
    SIGHTINGS_DIR.mkdir(parents=True, exist_ok=True)
    path = SIGHTINGS_DIR / f"{today}.csv.gz"
    rows = {}
    if path.exists():
        with gzip.open(path, "rt", newline="", encoding="utf-8") as handle:
            rows = {row["id"]: row for row in csv.DictReader(handle)}
    rows.update({row["id"]: row for row in seen})
    with gzip.open(path, "wt", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=SIGHTING_COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for key in sorted(rows):
            writer.writerow(rows[key])
    return path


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    session = commands.add_parser("session", help="one short session: due slices, then coordinates")
    session.add_argument("--types", nargs="+", default=PROPERTY_TYPES, choices=PROPERTY_TYPES)
    session.add_argument("--cities", nargs="+", default=CITIES)
    session.add_argument("--minutes", type=float, default=30, help="time budget")
    session.add_argument("--max-requests", type=int, help=f"request cap (default {MAX_REQUESTS['session']})")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return run_session(args.types, args.cities, args.minutes, args.max_requests)


if __name__ == "__main__":
    sys.exit(main())
