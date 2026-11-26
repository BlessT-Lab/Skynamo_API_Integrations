"""A lookup cache on this PC, so a geocoding run is never wasted.

Nominatim answers one lookup a second, so 87,000 customers is a day of
lookups. Without a cache, cancelling at hour five threw five hours away and
the next Preview started again from the first customer. With it, every answer
is committed the moment it arrives; a re-run answers those customers from disk
(no request, no one-second wait) and carries on where the last one stopped.
Nominatim's usage policy also requires caching: "Results must be cached on
your side."

What is kept, per lookup: the coordinates, precision and matched address
OpenStreetMap returned, or "not found". The KEY is a SHA-256 of the query -
the customer's own address is never stored in the clear. Not keyed by
instance: the same address gives the same answer on any instance, and the
instance name is never written to disk (see settings.py).

Never cached: a lookup OpenStreetMap did not answer (GeocodeUnavailable).
Entries expire (GEOCODE_CACHE_*_DAYS), and GEOCODE_CACHE_VERSION retires them
all when what an answer means changes.

The cache must never break geocoding. A file that cannot be opened, read or
written (locked, read-only, disk full, corrupt) turns the cache off for the
run and records why in `.error`; lookups carry on, uncached.
"""

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from .config import (
    GEOCODE_CACHE_FOUND_DAYS, GEOCODE_CACHE_NOT_FOUND_DAYS,
    GEOCODE_CACHE_VERSION,
)
from .geocoder import Geocoder, GeocodeResult, _query_parts

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lookups (
    key               TEXT PRIMARY KEY,
    found             INTEGER NOT NULL,
    lat               REAL,
    lng               REAL,
    precision         TEXT,
    formatted_address TEXT,
    partial_match     INTEGER,
    country_code      TEXT,
    postcode          TEXT,
    fetched_at        TEXT NOT NULL
)
"""

_MISS = object()        # "not in the cache" - distinct from a cached None


def lookup_key(provider, query, country=None):
    """A one-way key for everything that decides a lookup's answer.

    The provider, the cache version, the country restriction, and both the
    structured components and the free-form text (the geocoder tries one and
    falls back to the other). Case and spacing are normalised the way the
    geocoder itself does not care about them.
    """
    text, structured = _query_parts(query)
    norm = {k: " ".join(str(v).split()).lower()
            for k, v in sorted(structured.items()) if v}
    material = json.dumps([GEOCODE_CACHE_VERSION, provider,
                           (country or "").lower(), norm,
                           " ".join(text.split()).lower()],
                          separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class GeocodeCache:
    """SQLite store of lookup answers. Never raises; see the module notes.

    One connection shared across threads (the GUI runs each Preview on a new
    worker thread), serialised by a lock. Each answer commits on its own: at
    one lookup a second the commit costs nothing, and a cancel, crash or
    power cut loses at most the lookup in flight.
    """

    def __init__(self, path, now=None):
        self.path = path
        self.error = ""
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._conn = None
        try:
            folder = os.path.dirname(path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            self._conn = sqlite3.connect(path, check_same_thread=False,
                                         timeout=5)
            self._conn.execute(_SCHEMA)
            self._conn.commit()
        except (OSError, sqlite3.Error) as exc:
            self._disable(exc)

    @property
    def available(self):
        return self._conn is not None

    def _disable(self, exc):
        self.error = f"{type(exc).__name__}: {exc}"
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
        self._conn = None

    def get(self, key):
        """A GeocodeResult, None (cached "not found"), or _MISS."""
        if self._conn is None:
            return _MISS
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT found, lat, lng, precision, formatted_address, "
                    "partial_match, country_code, postcode, fetched_at "
                    "FROM lookups WHERE key = ?", (key,)).fetchone()
        except sqlite3.Error as exc:
            self._disable(exc)
            return _MISS
        if row is None:
            return _MISS
        found, lat, lng, precision, address, partial, cc, pc, fetched = row
        try:
            age = self._now() - datetime.fromisoformat(fetched)
        except (TypeError, ValueError):
            return _MISS
        limit = GEOCODE_CACHE_FOUND_DAYS if found else GEOCODE_CACHE_NOT_FOUND_DAYS
        if age > timedelta(days=limit):
            return _MISS                    # expired: look it up again
        if not found:
            return None
        result = GeocodeResult(lat, lng, precision, address or "",
                               bool(partial), country_code=cc or "",
                               postcode=pc or "")
        result.from_cache = True
        return result

    def put(self, key, result):
        """Store an answer: a GeocodeResult, or None for "not found"."""
        if self._conn is None:
            return
        if result is None:
            values = (key, 0, None, None, None, None, None, None, None)
        else:
            values = (key, 1, result.lat, result.lng, result.precision,
                      result.formatted_address, int(bool(result.partial_match)),
                      result.country_code, result.postcode)
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT OR REPLACE INTO lookups (key, found, lat, lng, "
                    "precision, formatted_address, partial_match, "
                    "country_code, postcode, fetched_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    values + (self._now().isoformat(),))
                self._conn.commit()
        except sqlite3.Error as exc:
            self._disable(exc)

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None


class CachedGeocoder(Geocoder):
    """Wraps a geocoder: answers from the cache, saves every new answer.

    Counts hits and lookups per run (reset_counts) so a front-end can say how
    much of a Preview the cache answered.
    """

    def __init__(self, inner, cache, provider="nominatim"):
        self.inner = inner
        self.cache = cache
        self.provider = provider
        self.reset_counts()

    def reset_counts(self):
        self.hits = 0
        self.lookups = 0

    def geocode(self, query, country=None):
        key = lookup_key(self.provider, query, country)
        cached = self.cache.get(key)
        if cached is not _MISS:
            self.hits += 1
            return cached
        # GeocodeUnavailable propagates uncached; GeocodeError too.
        result = self.inner.geocode(query, country=country)
        self.lookups += 1
        self.cache.put(key, result)
        return result

    def validate(self, country=None):
        """Always asks the provider itself - this is the "can we reach it?"
        check, and a cached answer would prove nothing."""
        return self.inner.validate(country=country)
