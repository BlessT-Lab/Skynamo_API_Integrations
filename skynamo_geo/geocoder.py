"""Geocoding providers.

`Geocoder` is the abstraction the engine depends on. `NominatimGeocoder`
(OpenStreetMap, free, no API key, throttled to 1 req/s per its usage policy)
is the only implementation.

`geocode()` accepts either a plain string or an `AddressQuery` (from
customers.build_query). Nominatim uses the query's structured components for a
markedly more accurate search and falls back to the free-form text. Results
carry the matched country code and postcode so the engine can validate that a
pin landed where the input said.
"""

import time

import requests

from .config import (
    ACCURACY_BY_PRECISION, DEFAULT_ACCURACY,
    LOW_CONFIDENCE_PRECISIONS, NOMINATIM_MIN_INTERVAL, NOMINATIM_RESULT_LIMIT,
    NOMINATIM_URL, NOMINATIM_USER_AGENT, REQUEST_TIMEOUT,
)


class GeocodeResult:
    """Outcome of a single successful geocode."""

    def __init__(self, lat, lng, precision, formatted_address, partial_match,
                 country_code="", postcode=""):
        self.lat = lat
        self.lng = lng
        self.precision = precision  # provider precision label (see config)
        self.formatted_address = formatted_address
        self.partial_match = partial_match
        self.country_code = country_code  # ISO alpha-2, upper-case, or ""
        self.postcode = postcode
        self.from_cache = False  # set by CachedGeocoder on a cache hit

    @property
    def accuracy(self):
        return ACCURACY_BY_PRECISION.get(self.precision, DEFAULT_ACCURACY)

    @property
    def is_low_confidence(self):
        """True if the match is coarse or only partially matched the input."""
        return self.partial_match or self.precision in LOW_CONFIDENCE_PRECISIONS


class GeocodeError(Exception):
    """Raised for fatal provider errors (e.g. persistent rate-limit blocks)."""


class GeocodeUnavailable(Exception):
    """The provider did not answer this one lookup (network or server error
    after retries). Not "not found" - None means that - and so never cached:
    caching a network blip as "no such address" would stick for weeks. The
    engine fails just this customer and carries on.
    """


def _query_parts(query):
    """Coerce a str or AddressQuery into (text, structured_dict)."""
    if isinstance(query, str):
        return query, {}
    return (getattr(query, "text", "") or "",
            getattr(query, "structured", {}) or {})


class Geocoder:
    """Base class. Implementations return a GeocodeResult or None (not found)."""

    def geocode(self, query, country=None):
        raise NotImplementedError

    def validate(self, country=None):
        """Probe the provider with a known address; raise GeocodeError if misconfigured."""
        self.geocode("Cape Town", country=country)


# Nominatim `addresstype` values bucketed into our precision labels.
# Anything not listed falls through to OSM_AREA (suburb/town/region level).
_OSM_BUILDING_TYPES = {
    "building", "house", "residential", "apartments", "detached",
    "amenity", "shop", "office", "industrial", "retail", "commercial",
    "tourism", "leisure", "craft", "place_of_worship", "school",
}
_OSM_ROAD_TYPES = {
    "road", "street", "highway", "pedestrian", "footway",
    "cycleway", "path", "track", "service",
}

# How specific each precision bucket is - used to rank candidates.
_OSM_BUCKET_RANK = {"OSM_BUILDING": 3, "OSM_ROAD": 2, "OSM_AREA": 1}


def osm_precision(addresstype):
    """Map a Nominatim addresstype to one of our precision labels."""
    if addresstype in _OSM_BUILDING_TYPES:
        return "OSM_BUILDING"
    if addresstype in _OSM_ROAD_TYPES:
        return "OSM_ROAD"
    return "OSM_AREA"


def _pick_best(results):
    """Choose the most precise Nominatim candidate.

    Ranks by precision bucket (building > road > area), breaking ties on
    Nominatim's own `importance` score.
    """
    def score(r):
        precision = osm_precision(r.get("addresstype") or r.get("type", ""))
        try:
            importance = float(r.get("importance") or 0)
        except (TypeError, ValueError):
            importance = 0.0
        return (_OSM_BUCKET_RANK.get(precision, 0), importance)

    return max(results, key=score)


class NominatimGeocoder(Geocoder):
    """OpenStreetMap's free geocoder (Nominatim). No API key required.

    The public usage policy requires an identifying User-Agent and at most
    one request per second; this class throttles itself so callers don't
    need to know about it.

    When given a structured query it uses Nominatim's structured search
    (street/city/state/postalcode/country), which is far more accurate than a
    free-form string; it falls back to the free-form text if that finds
    nothing. Either way it fetches several candidates and keeps the most
    precise one rather than blindly taking the first.
    """

    def __init__(self, retries=2):
        self.retries = retries
        self.session = requests.Session()
        self.session.headers["User-Agent"] = NOMINATIM_USER_AGENT
        self._last_request = 0.0

    def _throttle(self):
        wait = NOMINATIM_MIN_INTERVAL - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def geocode(self, query, country=None):
        """Geocode one address via Nominatim. Returns a GeocodeResult or None.

        Tries a structured search first (when the query has components), then
        the free-form text. None means not found. GeocodeUnavailable means
        Nominatim did not answer (network/server error after retries). A
        GeocodeError is raised when Nominatim blocks us (persistent 403/429) so
        the caller stops instead of hammering the service.
        """
        text, structured = _query_parts(query)
        if structured:
            result = self._search(dict(structured), country)
            if result is not None:
                return result
        if text:
            return self._search({"q": text}, country)
        return None

    def _search(self, base_params, country):
        """Run one Nominatim search (structured or free-form) with retries."""
        params = dict(base_params)
        params.update({"format": "jsonv2", "addressdetails": 1,
                       "limit": NOMINATIM_RESULT_LIMIT, "dedupe": 1})
        if country:
            params["countrycodes"] = country.lower()

        for attempt in range(self.retries + 1):
            self._throttle()
            try:
                resp = self.session.get(NOMINATIM_URL, params=params,
                                        timeout=REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                if attempt < self.retries:
                    time.sleep(2)
                    continue
                raise GeocodeUnavailable(f"OpenStreetMap could not be reached: "
                                         f"{type(exc).__name__}")
            if resp.status_code in (403, 429):
                if attempt < self.retries:
                    time.sleep(5)
                    continue
                raise GeocodeError(
                    f"Nominatim blocked the request (HTTP {resp.status_code}). "
                    "The free OpenStreetMap service rate-limits heavy use - "
                    "wait a while and retry.")
            try:
                resp.raise_for_status()
                results = resp.json()
            except (requests.RequestException, ValueError):
                if attempt < self.retries:
                    time.sleep(2)
                    continue
                raise GeocodeUnavailable(f"OpenStreetMap answered HTTP "
                                         f"{resp.status_code} or an unreadable "
                                         f"response")

            if not results:
                return None
            return self._to_result(_pick_best(results))
        raise GeocodeUnavailable("OpenStreetMap did not answer")

    def _to_result(self, top):
        address = top.get("address") or {}
        return GeocodeResult(
            lat=float(top["lat"]),
            lng=float(top["lon"]),
            precision=osm_precision(top.get("addresstype")
                                    or top.get("type", "")),
            formatted_address=top.get("display_name", ""),
            partial_match=False,
            country_code=(address.get("country_code") or "").upper(),
            postcode=address.get("postcode", "") or "",
        )
