"""Offline tests for src/metrocuadrado_sweep.py: run with  python -m pytest tests"""
import json

import pytest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import metrocuadrado_sweep as m  # noqa: E402


def page(payload: str) -> str:
    """Wrap text the way Next.js embeds it: a JSON string inside a script push call."""
    return f'<script>self.__next_f.push([1,{json.dumps(payload)}])</script>'


def result(listing_id, barrio="LAURELES", rooms="3", link=None):
    return {
        "midinmueble": listing_id, "link": link or f"/inmueble/venta-apartamento-medellin/{listing_id}",
        "mtipoinmueble": {"id": "1", "nombre": "Apartamento"}, "mvalorventa": 500000000, "marea": 80,
        "mareac": 85, "mnrocuartos": rooms, "mnrobanos": "2", "mnrogarajes": "1", "estrato": 5,
        "mciudad": {"id": "3", "nombre": "Medellín"}, "mzona": None, "mbarrio": barrio,
        "mnombrecomunbarrio": barrio.title(), "mestadoinmueble": "Usado", "data": {"mvaloradministracion": "400000"},
        "featured": ["area:80", " tiempoConstruido:Entre 5 y 10 años", " nroPiso:7", " ascensor:S", " conPiscina:N"],
    }


def search_page(results, total):
    return page('x:["$","$L1",null,{"initialResults":' + json.dumps({"totalHits": total, "results": results}) + "}]")


def test_search_results_and_row_flattening():
    results, total = m.search_results(search_page([result("A")], 1))
    assert total == 1
    row = m.listing_row(results[0], "apartamento", "medellin")
    assert row["rooms"] == 3 and row["built_area"] == 85 and row["admin_fee"] == 400000
    assert row["built_time"] == "Entre 5 y 10 años" and row["floor"] == 7
    assert row["amenities"] == "ascensor"


def test_projects_are_skipped():
    assert not m.is_wanted(result("P", link="/proyecto/xyz/P"))
    assert m.is_wanted(result("A"))


def test_coordinates_and_null_island():
    html = page('{"coordinates":{"lon":-75.55,"lat":6.2},"title":"x"}')
    assert m.listing_coordinates(html) == (6.2, -75.55)
    assert m.listing_coordinates(page('{"coordinates":{"lon":0,"lat":0}}')) is None


def test_slug():
    assert m.slug("Los Balsos No. 1") == "los-balsos-no-1"
    assert m.slug("Belén") == "belen"
    assert m.slug("") is None


class FakeFetcher:
    """Serves search pages from a dict of URL -> (results, total); the site shows at most 2."""

    def __init__(self, pages):
        self.pages, self.urls = pages, []

    def get(self, url):
        self.urls.append(url)
        results, total = self.pages.get(url, ([], 0))
        return search_page(results[:2], total)


def test_overflowing_search_is_split_by_stratum_and_neighbourhood():
    base = "https://www.metrocuadrado.com/apartamento/venta/medellin/"
    a, b, c = result("A", "LAURELES"), result("B", "BELEN"), result("C", "BELEN")
    fetcher = FakeFetcher({
        base: ([a, b], 3),                         # overflows: 3 results, 2 shown
        base + "estrato-5/": ([a, b], 3),          # still overflows
        base + "laureles/": ([a], 1),
        base + "belen/": ([b, c], 2),              # complete
    })
    rows, coverage = m.sweep_search(fetcher, "apartamento", "medellin", set(), deadline=float("inf"))
    assert {r["id"] for r in rows} == {"A", "B", "C"}
    assert coverage.site_total == 3
    assert base + "belen/" in fetcher.urls


def test_merge_keeps_first_seen_and_location():
    stored = {"A": {"id": "A", "first_seen": "2026-01-01", "lat": "6.2", "lon": "-75.5", "sale_price": 1}}
    merged = m.merge(stored, [{"id": "A", "sale_price": 2}, {"id": "B", "sale_price": 3}], "2026-02-01")
    assert merged["A"]["first_seen"] == "2026-01-01" and merged["A"]["lat"] == "6.2"
    assert merged["A"]["sale_price"] == 2 and merged["A"]["last_seen"] == "2026-02-01"
    assert merged["B"]["first_seen"] == "2026-02-01"


def test_fetcher_backs_off_when_throttled(monkeypatch):
    class Response:
        def __init__(self, status, headers=None):
            self.status_code, self.headers, self.text = status, headers or {}, "ok"

    answers = [Response(429, {"Retry-After": "7"}), Response(429), Response(200)]

    class Session:
        def get(self, url, timeout):
            return answers.pop(0)

    sleeps = []
    monkeypatch.setattr(m.time, "sleep", sleeps.append)
    fetcher = m.Fetcher(Session())
    assert fetcher.get("https://example.test/") == "ok"
    assert fetcher.throttled == 2
    assert 7 in sleeps and 120 in sleeps  # Retry-After honoured, otherwise a minute per attempt
    # Pause doubled twice, then one success; the floor rose to 1.5x the pause before the 2nd throttle.
    assert fetcher.floor == pytest.approx(m.DELAY_SECONDS * 3)
    assert fetcher.delay == pytest.approx(m.DELAY_SECONDS * 4 * 0.97)


def test_retry_after_parsing():
    assert m.retry_after("30", default=60) == 30
    assert m.retry_after("Wed, 21 Oct 2026 07:28:00 GMT", default=60) == 60
    assert m.retry_after("9999", default=60) == 300


class _Response:
    def __init__(self, status, text="ok", headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}


class _Session:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0

    def get(self, url, timeout):
        self.calls += 1
        return self.answers.pop(0)


def test_fetcher_stops_for_good_on_403(monkeypatch):
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    session = _Session([_Response(403)])
    fetcher = m.Fetcher(session)
    assert fetcher.get("https://example.test/a") is None
    assert "403" in fetcher.stopped
    assert fetcher.get("https://example.test/b") is None and session.calls == 1  # no more requests


def test_fetcher_stops_on_a_bot_check_page(monkeypatch):
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    fetcher = m.Fetcher(_Session([_Response(200, "<script src=/_Incapsula_Resource?x></script>")]))
    assert fetcher.get("https://example.test/") is None and "bot-check" in fetcher.stopped


def test_fetcher_stops_when_throttling_does_not_clear_and_at_the_cap(monkeypatch):
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    fetcher = m.Fetcher(_Session([_Response(429)] * m.RETRIES))
    assert fetcher.get("https://example.test/") is None and "still throttled" in fetcher.stopped

    capped = m.Fetcher(_Session([_Response(200)] * 5), max_requests=2)
    assert capped.get("https://example.test/1") == "ok" and capped.get("https://example.test/2") == "ok"
    assert capped.get("https://example.test/3") is None and "cap" in capped.stopped


def test_fetcher_obeys_robots_txt(monkeypatch):
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    session = _Session([])
    fetcher = m.Fetcher(session)
    fetcher.robots = m.urllib.robotparser.RobotFileParser()
    fetcher.robots.parse(["User-agent: *", "Disallow: /private/"])
    assert fetcher.get("https://example.test/private/x") is None and session.calls == 0 and not fetcher.stopped
