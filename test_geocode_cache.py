"""Offline tests for the lookup cache: a cancelled run is never lost.

Uses a temporary file and fake geocoders - no network, nothing in %APPDATA%.
"""

import os
import shutil
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone

import requests

from skynamo_geo import engine, geocode_cache, geocoder as geocoder_module
from skynamo_geo.config import (
    GEOCODE_CACHE_FOUND_DAYS, GEOCODE_CACHE_NOT_FOUND_DAYS, ROLE_CITY,
    ROLE_STREET, STATUS_GEOCODE_FAILED, STATUS_PENDING,
)
from skynamo_geo.customers import AddressQuery
from skynamo_geo.geocode_cache import CachedGeocoder, GeocodeCache, lookup_key
from skynamo_geo.geocoder import (
    GeocodeError, GeocodeResult, GeocodeUnavailable, NominatimGeocoder,
)


class FakeGeocoder:
    """Finds anything with 'Rd' in it; records every lookup it is asked."""

    def __init__(self, fail_with=None):
        self.calls = []
        self.fail_with = fail_with

    def geocode(self, query, country=None):
        text = query if isinstance(query, str) else query.text
        self.calls.append(text)
        if self.fail_with:
            raise self.fail_with
        if "Rd" in text:
            return GeocodeResult(-33.9, 18.4, "OSM_BUILDING", "OSM match",
                                 True, country_code="ZA", postcode="8001")
        return None

    def validate(self, country=None):
        self.calls.append("validate")


tmp = tempfile.mkdtemp(prefix="skynamo_geocache_")
path = os.path.join(tmp, "nested", "geocode_cache.db")
try:
    # --- the key ------------------------------------------------------------
    q = AddressQuery(text="1 Main Rd, Cape Town",
                     structured={"street": "1 Main Rd", "city": "Cape Town"})
    same = AddressQuery(text="1  MAIN rd,  cape town",
                        structured={"city": "cape town", "street": "1 main RD"})
    key = lookup_key("nominatim", q, "ZA")
    assert lookup_key("nominatim", same, "za") == key, "case/spacing don't matter"
    assert lookup_key("nominatim", q, None) != key, "country restriction matters"
    assert lookup_key("google", q, "ZA") != key, "provider matters"
    assert lookup_key("nominatim", "1 Main Rd, Cape Town", "ZA") != key, \
        "structured components matter"
    assert len(key) == 64 and "main" not in key.lower()

    # --- round trip, and "not found" is remembered too -----------------------
    cache = GeocodeCache(path)
    assert cache.available and cache.error == "", cache.error
    inner = FakeGeocoder()
    geo = CachedGeocoder(inner, cache)
    first = geo.geocode(q, country="ZA")
    again = geo.geocode(same, country="ZA")
    assert inner.calls == ["1 Main Rd, Cape Town"], "second asked from cache"
    assert again.from_cache and not first.from_cache
    for field in ("lat", "lng", "precision", "formatted_address",
                  "partial_match", "country_code", "postcode", "accuracy"):
        assert getattr(again, field) == getattr(first, field), field
    assert geo.geocode("Nowhere", country="ZA") is None
    assert geo.geocode("Nowhere", country="ZA") is None
    assert inner.calls.count("Nowhere") == 1, "not-found is cached as well"
    assert (geo.hits, geo.lookups) == (2, 2)
    geo.reset_counts()
    assert (geo.hits, geo.lookups) == (0, 0)

    # the customer's own address is never stored in the clear
    geo.geocode("42 Secret Rd", country="ZA")
    cache.close()
    with open(path, "rb") as f:
        raw = f.read()
    assert b"Secret" not in raw and b"Main Rd, Cape" not in raw

    # --- "OpenStreetMap did not answer" is never cached ----------------------
    cache = GeocodeCache(path)
    flaky = FakeGeocoder(fail_with=GeocodeUnavailable("network down"))
    geo = CachedGeocoder(flaky, cache)
    for _ in range(2):
        try:
            geo.geocode("7 Flaky Rd")
            raise AssertionError("GeocodeUnavailable was swallowed")
        except GeocodeUnavailable:
            pass
    assert flaky.calls == ["7 Flaky Rd"] * 2, "asked again, not cached"
    flaky.fail_with = None
    assert geo.geocode("7 Flaky Rd") is not None, "answered once it is back"
    # ...nor is a block
    blocked = CachedGeocoder(FakeGeocoder(fail_with=GeocodeError("403")), cache)
    try:
        blocked.geocode("8 Blocked Rd")
        raise AssertionError("GeocodeError was swallowed")
    except GeocodeError:
        pass
    assert geocode_cache._MISS is cache.get(lookup_key("nominatim", "8 Blocked Rd"))
    # validate always asks the provider - a cached answer proves nothing
    geo.validate()
    assert flaky.calls[-1] == "validate"
    cache.close()

    # --- THE POINT: cancel a run, start again, nothing is looked up twice -----
    os.remove(path)
    customers = [{"id": i, "name": f"C{i}", "code": f"K{i}",
                  "custom_fields": [{"name": "Street", "value": f"{i} Main Rd"},
                                    {"name": "City", "value": "Cape Town"}]}
                 for i in range(1, 11)]
    roles = [("Street", ROLE_STREET), ("City", ROLE_CITY)]
    checked = engine.verify_customers(customers, roles)

    first_run = FakeGeocoder()
    geo = CachedGeocoder(first_run, GeocodeCache(path))
    stop = {"n": 0}

    def cancel_after_four():
        stop["n"] += 1
        return stop["n"] > 4

    partial = engine.geocode_customers(geo, checked,
                                       should_cancel=cancel_after_four)
    assert len(partial) == 4 and len(first_run.calls) == 4
    geo.cache.close()                     # the app closed, or crashed

    second_run = FakeGeocoder()
    geo = CachedGeocoder(second_run, GeocodeCache(path))
    plans = engine.geocode_customers(geo, checked)
    assert [p.customer_id for p in plans] == list(range(1, 11))
    assert all(p.status == STATUS_PENDING for p in plans)
    assert (geo.hits, geo.lookups) == (4, 6)
    assert second_run.calls == [f"{i} Main Rd, Cape Town" for i in range(5, 11)], \
        "only the customers the cancelled run never reached are looked up"
    assert [p.result.from_cache for p in plans] == [True] * 4 + [False] * 6
    geo.cache.close()

    # --- one unanswered lookup fails that customer only, and is retried ------
    class DownForOne(FakeGeocoder):
        def geocode(self, query, country=None):
            if query.text.startswith("3 "):
                self.calls.append(query.text)
                raise GeocodeUnavailable("OpenStreetMap did not answer")
            return super().geocode(query, country)

    os.remove(path)
    down = DownForOne()
    geo = CachedGeocoder(down, GeocodeCache(path))
    plans = engine.geocode_customers(geo, checked)
    by_id = {p.customer_id: p for p in plans}
    assert len(plans) == 10, "the run carried on past the unanswered lookup"
    assert by_id[3].status == STATUS_GEOCODE_FAILED
    assert "Preview again" in by_id[3].notes and not by_id[3].include
    retry = FakeGeocoder()
    geo.inner = retry
    engine.geocode_customers(geo, checked)
    assert retry.calls == ["3 Main Rd, Cape Town"], "only the unanswered one"
    geo.cache.close()

    # --- expiry --------------------------------------------------------------
    clock = {"now": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    aged = os.path.join(tmp, "aged.db")
    cache = GeocodeCache(aged, now=lambda: clock["now"])
    cache.put("found", GeocodeResult(1.0, 2.0, "OSM_ROAD", "x", False))
    cache.put("missing", None)
    clock["now"] += timedelta(days=GEOCODE_CACHE_NOT_FOUND_DAYS - 1)
    assert cache.get("missing") is None and cache.get("found") is not None
    clock["now"] += timedelta(days=2)
    assert cache.get("missing") is geocode_cache._MISS, "not-found expired"
    assert cache.get("found") is not geocode_cache._MISS
    clock["now"] = (datetime(2026, 1, 1, tzinfo=timezone.utc)
                    + timedelta(days=GEOCODE_CACHE_FOUND_DAYS + 1))
    assert cache.get("found") is geocode_cache._MISS, "found expired"
    cache.close()

    # a version bump retires every old answer
    cache = GeocodeCache(path)
    geo = CachedGeocoder(FakeGeocoder(), cache)
    geo.geocode("9 Old Rd")
    real_version = geocode_cache.GEOCODE_CACHE_VERSION
    geocode_cache.GEOCODE_CACHE_VERSION = real_version + 1
    try:
        geo.geocode("9 Old Rd")
        assert geo.inner.calls == ["9 Old Rd"] * 2
    finally:
        geocode_cache.GEOCODE_CACHE_VERSION = real_version
    cache.close()

    # --- the cache never breaks geocoding -------------------------------------
    # a path that cannot be a database (it is a folder)
    folder = os.path.join(tmp, "a_folder")
    os.makedirs(folder)
    broken = GeocodeCache(folder)
    assert not broken.available and broken.error, "says why"
    inner = FakeGeocoder()
    geo = CachedGeocoder(inner, broken)
    assert geo.geocode("1 Main Rd") is not None
    assert geo.geocode("1 Main Rd") is not None
    assert len(inner.calls) == 2, "uncached, but working"

    # a database that starts failing mid-run (disk full, file locked)
    cache = GeocodeCache(os.path.join(tmp, "mid.db"))

    class FailingConnection:
        def execute(self, *a, **kw):
            raise sqlite3.OperationalError("database or disk is full")

        def close(self):
            pass

    cache._conn = FailingConnection()
    geo = CachedGeocoder(FakeGeocoder(), cache)
    assert geo.geocode("2 Main Rd") is not None      # must not raise
    assert not cache.available and "disk is full" in cache.error
    assert geo.geocode("2 Main Rd") is not None

    # usable from another thread than the one that opened it (the GUI runs
    # each Preview on a new worker thread)
    cache = GeocodeCache(os.path.join(tmp, "threads.db"))
    geo = CachedGeocoder(FakeGeocoder(), cache)
    geo.geocode("5 Main Rd")
    seen = []
    worker = threading.Thread(target=lambda: seen.append(geo.geocode("5 Main Rd")))
    worker.start()
    worker.join()
    assert seen[0].from_cache and cache.error == "", cache.error
    cache.close()

    # --- Nominatim says "did not answer", distinct from "not found" ----------
    real_sleep = geocoder_module.time.sleep
    geocoder_module.time.sleep = lambda _s: None
    try:
        nominatim = NominatimGeocoder(retries=1)
        nominatim._throttle = lambda: None

        def no_network(*_a, **_kw):
            raise requests.ConnectionError("unreachable")

        nominatim.session.get = no_network
        try:
            nominatim.geocode("1 Main Rd")
            raise AssertionError("a network failure looked like 'not found'")
        except GeocodeUnavailable as exc:
            assert "could not be reached" in str(exc)

        class Response:
            def __init__(self, status, body):
                self.status_code, self._body = status, body

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise requests.HTTPError(str(self.status_code))

            def json(self):
                return self._body

        nominatim.session.get = lambda *_a, **_kw: Response(500, None)
        try:
            nominatim.geocode("1 Main Rd")
            raise AssertionError("a server error looked like 'not found'")
        except GeocodeUnavailable as exc:
            assert "500" in str(exc)
        nominatim.session.get = lambda *_a, **_kw: Response(200, [])
        assert nominatim.geocode("1 Main Rd") is None, "empty answer = not found"
    finally:
        geocoder_module.time.sleep = real_sleep
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("All geocode cache tests passed")
