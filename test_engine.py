"""Smoke tests for the engine: preview produces correct plans and performs
no writes; write_locations only PATCHes included+writable rows."""

from skynamo_geo import engine
from skynamo_geo.geocoder import GeocodeResult
from skynamo_geo.config import (
    STATUS_PENDING, STATUS_SKIPPED_HAS_COORDS, STATUS_SKIPPED_NO_ADDRESS,
    STATUS_GEOCODE_FAILED, STATUS_UPDATED, STATUS_UPDATED_LOW_CONF,
    ROLE_STREET, ROLE_CITY, ROLE_POSTCODE,
)


class FakeGeocoder:
    """Returns OSM_BUILDING for known streets, OSM_AREA for 'Town', None else.

    Reads the query's single-line text (accepts AddressQuery or str) and
    records it so tests can assert what was actually sent.
    """
    def __init__(self, country_code="ZA", postcode=""):
        self.calls = []
        self.country_code = country_code
        self.postcode = postcode

    def geocode(self, query, country=None):
        text = query if isinstance(query, str) else query.text
        self.calls.append(text)
        if "Main" in text:
            return GeocodeResult(-33.9, 18.4, "OSM_BUILDING", "1 Main Rd", False,
                                 country_code=self.country_code,
                                 postcode=self.postcode)
        if "Town" in text:
            return GeocodeResult(-33.7, 19.0, "OSM_AREA", "Town", False,
                                 country_code=self.country_code)
        return None


class FakeClient:
    def __init__(self):
        self.patched = []

    def update_location(self, cid, lat, lng, accuracy=None, is_approximate=False):
        self.patched.append((cid, lat, lng, accuracy, is_approximate))
        return True, ""


def cust(cid, fields=None, loc=None):
    c = {"id": cid, "name": f"C{cid}", "code": f"K{cid}",
         "custom_fields": [{"name": k, "value": v} for k, v in (fields or {}).items()]}
    if loc:
        c["location"] = loc
    return c


ROLES = [("Street", ROLE_STREET), ("City", ROLE_CITY)]

customers = [
    cust(1, {"Street": "1 Main Rd", "City": "Cape Town"}),          # OSM_BUILDING precise
    cust(2, {"Street": "", "City": "Town"}),                        # OSM_AREA low-conf
    cust(3, {"Street": "", "City": ""}),                            # no address
    cust(4, {"Street": "Nowhere"}, ),                               # geocode fail (None)
    cust(5, {"Street": "1 Main Rd"}, loc={"latitude": -33.9, "longitude": 18.4}),  # has coords
]

def preview(geocoder, rows, roles, replace_existing=False, country=None,
            should_cancel=None):
    """Check, then geocode - the front-ends' order. Returns every Plan."""
    checked = engine.verify_customers(rows, roles,
                                      replace_existing=replace_existing)
    kw = {"should_cancel": should_cancel} if should_cancel else {}
    return checked.omitted + engine.geocode_customers(
        geocoder, checked, country=country, **kw)


geo = FakeGeocoder()
plans = preview(geo, customers, ROLES, replace_existing=False)

by_id = {p.customer_id: p for p in plans}
assert by_id[1].status == STATUS_PENDING and not by_id[1].low_confidence
assert by_id[1].include is True
assert by_id[2].status == STATUS_PENDING and by_id[2].low_confidence
assert by_id[3].status == STATUS_SKIPPED_NO_ADDRESS and by_id[3].include is False
assert by_id[4].status == STATUS_GEOCODE_FAILED and by_id[4].include is False
assert by_id[5].status == STATUS_SKIPPED_HAS_COORDS
# Customer 5 should NOT have been geocoded at all (skipped before geocode)
assert "1 Main Rd, Cape Town" in geo.calls  # cust 1 (combined fields)
assert "Town" in geo.calls                  # cust 2
assert len(geo.calls) == 3                   # custs 1, 2, 4 only (3 & 5 skipped)

# Preview performs NO writes: prove by writing with a fresh client and checking
# only the included rows (1 and 2) get PATCHed.
client = FakeClient()
# Deselect the low-confidence row 2 to simulate user review
by_id[2].include = False
report = engine.write_locations(client, plans)
patched_ids = [row[0] for row in client.patched]
assert patched_ids == [1], patched_ids  # only row 1 written
assert by_id[1].status == STATUS_UPDATED
# Row 1 accuracy must be the OSM_BUILDING value (25), is_approximate False
assert client.patched[0][3] == 25 and client.patched[0][4] is False

# Re-include row 2 and write again -> it should PATCH with OSM_AREA/low-conf
client2 = FakeClient()
by_id[2].include = True
engine.write_locations(client2, [by_id[2]])
assert client2.patched[0][0] == 2
assert client2.patched[0][4] is True  # is_approximate
assert by_id[2].status == STATUS_UPDATED_LOW_CONF

# Cancel stops geocoding early
geo2 = FakeGeocoder()
stop_after = {"n": 0}
def cancel():
    stop_after["n"] += 1
    return stop_after["n"] > 2
plans2 = engine.geocode_customers(
    geo2, engine.verify_customers(customers, ROLES), should_cancel=cancel)
assert len(plans2) <= 2 and len(geo2.calls) <= 2, len(plans2)

# --- Result validation: a country mismatch flags an otherwise-precise match ---
geo_wrong = FakeGeocoder(country_code="US")   # OSM_BUILDING but wrong country
val_customers = [cust(10, {"Street": "1 Main Rd", "City": "Cape Town"})]
val_plans = preview(geo_wrong, val_customers, ROLES,
                                     country="ZA")
vp = val_plans[0]
assert vp.status == STATUS_PENDING
assert vp.low_confidence is True, "country mismatch should force low confidence"
assert "country mismatch" in vp.notes

# A matching country on a precise result stays high confidence
geo_ok = FakeGeocoder(country_code="ZA")
ok_plans = preview(geo_ok, val_customers, ROLES, country="ZA")
assert ok_plans[0].low_confidence is False

# --- Postcode mismatch also flags (structured postcode vs matched postcode) ---
geo_pc = FakeGeocoder(country_code="ZA", postcode="9999")
pc_customers = [cust(11, {"Street": "1 Main Rd", "Zip": "8001"})]
pc_roles = [("Street", ROLE_STREET), ("Zip", ROLE_POSTCODE)]
pc_plans = preview(geo_pc, pc_customers, pc_roles, country="ZA")
assert pc_plans[0].low_confidence is True
assert "postcode mismatch" in pc_plans[0].notes

# --- The customer check runs first, needs no network, and leaves out ---------
#     customers without an address and (unless replacing) those located.
from skynamo_geo.config import ROLE_COUNTRY, ROLE_STATE, VERIFY_PROGRESS_EVERY

LOCATED = {"latitude": -33.9, "longitude": 18.4}
check_roles = [("Street", ROLE_STREET), ("City", ROLE_CITY),
               ("Province", ROLE_STATE), ("Country", ROLE_COUNTRY)]
mixed = [
    cust(20, {"Street": "1 Main Rd"}),                                 # geocode
    cust(21, {}),                                                      # no fields
    cust(22, {"Street": "  ", "City": "N/A"}),                         # junk only
    cust(23, {"Province": "Western Cape", "Country": "South Africa"}), # too vague
    cust(24, {"City": "Town"}, loc=LOCATED),                           # located
    cust(25, {}, loc=LOCATED),                                         # located, no address
    cust(26, {"City": "Town"}, loc={"latitude": 0, "longitude": "0"}), # zero = missing
]
checked = engine.verify_customers(mixed, check_roles)
assert [c["id"] for c, _q in checked.to_geocode] == [20, 26]
left = {p.customer_id: p for p in checked.omitted}
assert left[21].status == left[22].status == STATUS_SKIPPED_NO_ADDRESS
assert left[23].status == STATUS_SKIPPED_NO_ADDRESS
assert "country or province" in left[23].notes, left[23].notes
assert left[24].status == left[25].status == STATUS_SKIPPED_HAS_COORDS
assert all(not p.include and not p.writable for p in checked.omitted)
assert checked.total == len(mixed) and not checked.cancelled
assert "2 to geocode" in checked.summary() and "3 without" in checked.summary()

# geocoding touches the verified customers only - never a left-out one
geo_check = FakeGeocoder()
geo_plans = engine.geocode_customers(geo_check, checked)
assert [p.customer_id for p in geo_plans] == [20, 26]
assert len(geo_check.calls) == 2, geo_check.calls

# Replace existing ticked: located customers with an address are geocoded
# again; one with no address is still left out, for the address reason
replacing = engine.verify_customers(mixed, check_roles, replace_existing=True)
assert [c["id"] for c, _q in replacing.to_geocode] == [20, 24, 26]
left = {p.customer_id: p for p in replacing.omitted}
assert left[25].status == STATUS_SKIPPED_NO_ADDRESS

# A check that did not finish cannot be geocoded from
cancelled = engine.verify_customers(
    [cust(i, {"Street": "1 Main Rd"}) for i in range(3 * VERIFY_PROGRESS_EVERY)],
    ROLES, should_cancel=lambda: True)
assert cancelled.cancelled
geo_never = FakeGeocoder()
try:
    engine.geocode_customers(geo_never, cancelled)
    raise AssertionError("geocoded from an unfinished check")
except ValueError:
    pass
assert geo_never.calls == []

# Progress is reported in steps, not per customer: 175,000 events would
# flood the GUI's queue for no visible gain
events = []
many = [cust(i, {}) for i in range(2 * VERIFY_PROGRESS_EVERY + 5)]
engine.verify_customers(many, ROLES, on_progress=events.append)
assert [e["index"] for e in events] == [
    VERIFY_PROGRESS_EVERY, 2 * VERIFY_PROGRESS_EVERY, len(many)], events
assert all(e["phase"] == "verify" for e in events)

print("All engine smoke tests passed")
