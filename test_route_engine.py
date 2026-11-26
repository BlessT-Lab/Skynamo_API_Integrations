"""Offline tests for the route planning engine.

A synthetic instance around Johannesburg with the awkward cases planted in it:
a customer with no coordinates, an inactive one, an approximate pin, a pin in
Cape Town, a broken frequency record, a "twice a week" customer, a visit
already scheduled, a customer two reps share, and a rep whose week is far too
full. The visit history is long enough to span several real pages, so the
interaction walk is exercised too.
"""

import csv
import json
import os
import random
import shutil
import tempfile
from datetime import date, datetime, timedelta

from skynamo_geo.config import (
    PAGE_SIZE, ROUTE_REPORT_FIELDNAMES, STATUS_RT_ALREADY,
    STATUS_RT_INVALID_FREQ, STATUS_RT_NO_LOCATION, STATUS_RT_NOT_FOUND,
    STATUS_RT_OUT_OF_RANGE, STATUS_RT_OVER_CAPACITY, STATUS_RT_PLANNED,
)
from skynamo_geo.route_engine import (
    UNPLANNED, RepInput, RouteOptions, build_route_plan, load_planning_data,
    write_report,
)
from skynamo_geo.routing import day_minutes, matrices

TODAY = date(2026, 10, 6)                 # a Tuesday
MONDAY = date(2026, 10, 12)               # the week being planned

# ---------------------------------------------------------------------------
# A synthetic instance
# ---------------------------------------------------------------------------
rng = random.Random(1006)


def cust(cid, lat, lng, assigned, approx=False, accuracy=25, code=None):
    return {"id": cid, "code": code or f"C{cid:03d}", "name": f"Shop {cid}",
            "active": True, "assigned_users": assigned,
            "location": {"latitude": lat, "longitude": lng,
                         "accuracy": accuracy, "is_approximate": approx}}


REP_A, REP_B, REP_C = 11, 22, 33
customers = []
for cid in range(1, 15):                   # rep A's patch, north
    customers.append(cust(cid, -26.10 + rng.uniform(-0.08, 0.08),
                          28.05 + rng.uniform(-0.08, 0.08), [REP_A]))
for cid in range(15, 27):                  # rep B's patch, south-west
    customers.append(cust(cid, -26.26 + rng.uniform(-0.08, 0.08),
                          27.93 + rng.uniform(-0.08, 0.08), [REP_B]))
customers.append(cust(27, 0, 0, [REP_A]))                     # no coordinates
customers.append(cust(28, -26.12, 28.04, [REP_A], approx=True, accuracy=3000))
customers.append(cust(29, -33.92, 18.42, [REP_A]))            # Cape Town pin
customers.append(cust(30, -26.11, 28.06, [REP_A, REP_B]))     # shared
customers.append(cust(31, -26.09, 28.03, [REP_A]))            # twice a week
inactive = cust(32, -26.10, 28.05, [REP_A])
inactive["active"] = False
customers.append(inactive)
for cid in range(40, 100):                 # rep C: far more than a week holds
    customers.append(cust(cid, -25.75 + rng.uniform(-0.1, 0.1),
                          28.19 + rng.uniform(-0.1, 0.1), [REP_C]))


def freq(cid, uid, f=1, c=1, p="week"):
    return {"customer_id": cid, "customer_code": f"C{cid:03d}",
            "customer_name": f"Shop {cid}", "user_id": uid,
            "frequency": f, "cycle": c, "period": p}


frequencies = []
frequencies += [freq(cid, REP_A) for cid in range(1, 15)]
frequencies += [freq(cid, REP_B, c=2) for cid in range(15, 27)]
frequencies += [freq(27, REP_A), freq(28, REP_A), freq(29, REP_A),
                freq(30, REP_A), freq(30, REP_B),
                freq(31, REP_A, f=2), freq(32, REP_A),
                freq(5, REP_A, f=0)]                           # broken record
frequencies += [freq(cid, REP_C) for cid in range(40, 100)]

# History: everyone seen 8-13 days ago, except 15-20 (seen 3 days ago, so not
# due on their fortnightly cycle) and 31 (never visited). Plus noise that is
# not a visit, which must be ignored.
interactions = []
iid = 0
for c in customers:
    cid = c["id"]
    if cid == 31:
        continue
    uids = c["assigned_users"]
    ago = 3 if 15 <= cid <= 20 else rng.randint(8, 13)
    for uid in uids:
        iid += 1
        interactions.append({"id": iid, "customer_id": cid, "user_id": uid,
                             "is_visit": True,
                             "date": f"{TODAY - timedelta(days=ago)}T10:15:00"})
while len(interactions) < 450:            # three pages of 200
    iid += 1
    interactions.append({"id": iid, "customer_id": rng.randint(1, 30),
                         "user_id": REP_A, "is_visit": False,
                         "date": f"{TODAY}T09:00:00"})

# An open visit for rep A at customer 3, inside the week; and a completed one
# that must NOT count.
scheduled = [
    {"id": 900, "customer_id": 3, "assigned_user_id": REP_A,
     "due_date": f"{MONDAY + timedelta(days=1)}T09:00:00",
     "create_date": f"{TODAY}T08:00:00"},
    {"id": 901, "customer_id": 4, "assigned_user_id": REP_A,
     "due_date": f"{MONDAY}T09:00:00", "completed_date": f"{TODAY}T08:00:00",
     "create_date": f"{TODAY}T08:00:00"},
]


class FakeClient:
    """Read-only fake honouring the API's shape: interactions only by page."""

    def __init__(self):
        self.calls = []

    def fetch_users(self, should_cancel=None):
        self.calls.append("users")
        return [{"id": u, "display_name": n} for u, n in
                ((REP_A, "Anna"), (REP_B, "Ben"), (REP_C, "Cara"))], ""

    def fetch_visit_frequencies(self, should_cancel=None):
        self.calls.append("frequencies")
        return list(frequencies), ""

    def fetch_all_customers(self, on_page=None, active_only=True):
        self.calls.append("customers")
        rows = [c for c in customers if c.get("active", True) or not active_only]
        if on_page:
            on_page(len(rows), len(rows))
        return rows

    def get_configuration(self, should_cancel=None):
        self.calls.append("configuration")
        return {"time_zone": {"utc_offset": "+02:00"}}, ""

    def fetch_scheduled_visits(self, created_since=None, should_cancel=None):
        assert isinstance(created_since, date), "filter is by create date only"
        self.calls.append("scheduled")
        return [v for v in scheduled
                if date.fromisoformat(v["create_date"][:10]) >= created_since], ""

    def fetch_interactions_page(self, page_number, should_cancel=None):
        assert page_number >= 1
        self.calls.append(("interactions", page_number))
        lo = (page_number - 1) * PAGE_SIZE
        return (interactions[lo:lo + PAGE_SIZE],
                {"total_item_count": len(interactions)}, "")


def reps(include_c=True):
    out = [RepInput(REP_A, "Anna", (-26.10, 28.05)),
           RepInput(REP_B, "Ben", (-26.26, 27.93), end=(-26.20, 28.00))]
    if include_c:
        out.append(RepInput(REP_C, "Cara", (-25.75, 28.19)))
    return out


ROLES = [("Address", "other")]
for c in customers:                        # an address for nav fallbacks
    c["custom_fields"] = [{"name": "Address", "value": f"{c['id']} Main Rd"}]

opts = RouteOptions(MONDAY, n_days=5, max_hours=8, max_stops=8,
                    address_roles=ROLES)
tmp = tempfile.mkdtemp(prefix="route_engine_")
try:
    cache = os.path.join(tmp, "history.json")

    # --- load: reads everything, writes nothing, walks the history ---------
    client = FakeClient()
    events = []
    data, err = load_planning_data(client, cache_path=cache, today=TODAY,
                                   on_progress=events.append)
    assert err == "", err
    pages = [c for c in client.calls if isinstance(c, tuple)]
    assert [p[1] for p in pages] == [1, 2, 3], pages
    assert len(data.customers) == len(customers) - 1      # inactive excluded
    assert data.visits[(1, REP_A)], "history should be keyed by pair"
    assert (31, REP_A) not in data.visits                  # never visited
    # non-visit interactions never count as a visit
    assert all(d < TODAY for ds in data.visits.values() for d in ds)
    assert [v["id"] for v in data.open_visits] == [900], data.open_visits
    est = [e for e in events if e["phase"] == "history" and e["status"] == "estimate"]
    assert est and "450 interactions" in est[0]["message"], est

    # the same day again reads one page (for the total) and uses the cache
    client2 = FakeClient()
    data2, err = load_planning_data(client2, cache_path=cache, today=TODAY)
    assert err == ""
    assert [c for c in client2.calls if isinstance(c, tuple)] == [("interactions", 1)]
    assert data2.visits == data.visits

    # a cancelled walk says so; an over-limit history refuses before walking
    walking = {"on": False}
    def note_history(ev):
        if ev["phase"] == "history":
            walking["on"] = True
    walker = FakeClient()
    _d, err = load_planning_data(walker, today=TODAY,
                                 on_progress=note_history,
                                 should_cancel=lambda: walking["on"])
    assert err == "Cancelled", err
    assert ("interactions", 3) not in walker.calls, "cancel must stop the walk"

    # --- build: pure ---------------------------------------------------------
    plan = build_route_plan(data, reps(), opts, instance="acme")
    by_status = {}
    for s in plan.stops:
        by_status.setdefault(s.status, []).append(s)

    # every unplanned stop says why, and its status is a known one
    for s in plan.stops:
        if s.status != STATUS_RT_PLANNED:
            assert s.status in UNPLANNED and s.notes and s.error, vars(s)
            assert s.day is None

    def one(status, cid):
        hits = [s for s in by_status.get(status, []) if s.customer_id == cid]
        assert hits, (status, cid, {k: len(v) for k, v in by_status.items()})
        return hits[0]

    one(STATUS_RT_NO_LOCATION, 27)
    one(STATUS_RT_NOT_FOUND, 32)
    one(STATUS_RT_INVALID_FREQ, 5)
    one(STATUS_RT_OUT_OF_RANGE, 29)
    one(STATUS_RT_ALREADY, 3)
    assert 4 in {s.customer_id for s in plan.planned()}, \
        "a COMPLETED scheduled visit must not count as covering the week"

    # customers seen 3 days ago on a fortnightly cycle are not due at all
    assert not {s.customer_id for s in plan.stops} & set(range(15, 21))

    # approximate pin: planned, flagged, navigates by address
    approx = one(STATUS_RT_PLANNED, 28)
    assert approx.approximate and "approximate" in approx.notes
    row = approx.to_report_row()
    assert "Main+Rd" in row["waze"] or "Main%20Rd" in row["waze"], row["waze"]
    exact = one(STATUS_RT_PLANNED, 1)
    assert "ll=" in exact.to_report_row()["waze"]

    # twice a week, never visited: two visits on different, spaced days
    twice = sorted((s for s in plan.planned() if s.customer_id == 31),
                   key=lambda s: s.day)
    assert len(twice) == 2, [vars(s) for s in plan.stops if s.customer_id == 31]
    assert (twice[1].day - twice[0].day).days >= twice[1].min_gap_days

    # the shared customer is visited by both reps; same-day overlap is noted
    shared = [s for s in plan.planned() if s.customer_id == 30]
    assert {s.user_id for s in shared} == {REP_A, REP_B}
    if shared[0].day == shared[1].day:
        assert all("also planned for" in s.notes for s in shared)

    # rep C has 60 customers due and 5 x 8 slots: the week is full
    over = [s for s in by_status.get(STATUS_RT_OVER_CAPACITY, [])
            if s.user_id == REP_C]
    kept = [s for s in plan.planned() if s.user_id == REP_C and s.occurrence == 1]
    assert over and len(kept) <= 40
    assert max(s.priority for s in over) <= min(s.priority for s in kept), \
        "a dropped stop must never outrank a planned one"

    # --- every day respects its limits, and its clock adds up ---------------
    for day in plan.days:
        assert day.date in plan.dates
        assert 1 <= len(day.stops) <= opts.max_stops
        pts = [day.start, day.end] + [(s.lat, s.lng) for s in day.stops]
        _k, m = matrices(pts, opts.road_factor, opts.speed_kmh,
                         opts.min_leg_minutes)
        used = day_minutes(list(range(2, len(pts))), m, 0, 1,
                           opts.service_minutes)
        assert used <= opts.max_minutes + 1e-6, (day.rep_name, day.date, used)
        assert [s.sequence for s in day.stops] == list(range(1, len(day.stops) + 1))
        t = day.leave
        for s in day.stops:
            assert s.arrive >= t and s.depart > s.arrive and s.day == day.date
            t = s.depart
        assert day.finish >= t
        assert day.leave.hour == 8 and day.leave.minute == 0

    # no customer is booked twice on one day by the same rep
    seen = set()
    for s in plan.planned():
        key = (s.user_id, s.customer_id, s.day)
        assert key not in seen, key
        seen.add(key)

    # a rep with no start address is warned about, not silently skipped
    no_start = reps(include_c=False) + [RepInput(REP_C, "Cara", None)]
    p2 = build_route_plan(data, no_start, opts)
    assert any("Cara" in w and "no start" in w for w in p2.warnings)
    assert not [s for s in p2.stops if s.user_id == REP_C]

    # --- deterministic, whatever order the records arrived in ---------------
    def fingerprint(p):
        return [(s.user_id, s.day, s.sequence, s.customer_id, s.status)
                for s in p.stops]
    again = build_route_plan(data, reps(), opts, instance="acme")
    assert fingerprint(again) == fingerprint(plan)
    shuffled = data.__class__()
    shuffled.__dict__.update(data.__dict__)
    shuffled.frequencies = list(reversed(data.frequencies))
    assert fingerprint(build_route_plan(shuffled, reps(), opts)) == fingerprint(plan)

    # --- the week can change after loading, without refetching -------------
    # The open visit at customer 3 is due in the week of 12 Oct. Planning the
    # FOLLOWING week from the same data must not treat it as covering that one.
    later = RouteOptions(MONDAY + timedelta(days=7), n_days=5, max_hours=8,
                         max_stops=8)
    p3 = build_route_plan(data, reps(include_c=False), later)
    assert not [s for s in p3.stops
                if s.customer_id == 3 and s.status == STATUS_RT_ALREADY]

    # --- turning what a person typed into a start point --------------------
    from skynamo_geo.route_engine import resolve_place

    class Found:
        def __init__(self, lat, lng, low, precision="OSM_AREA"):
            self.lat, self.lng = lat, lng
            self.is_low_confidence, self.precision = low, precision

    class FakeGeocoder:
        def __init__(self, result):
            self.result, self.asked = result, []
        def geocode(self, text):
            self.asked.append(text)
            return self.result

    geo = FakeGeocoder(Found(-26.1, 28.05, low=False))
    assert resolve_place("-26.1, 28.05", geo) == ((-26.1, 28.05),
                                                  "coordinates as typed", "")
    assert geo.asked == [], "typed coordinates are never looked up"
    point, note, err = resolve_place("Sandton City", geo)
    assert point == (-26.1, 28.05) and err == "" and geo.asked == ["Sandton City"]
    point, note, err = resolve_place("Somewhere", FakeGeocoder(
        Found(-26.0, 28.0, low=True)))
    assert point and "approximate" in note, note
    assert resolve_place("Nowhere", FakeGeocoder(None))[2].startswith("address not found")
    assert resolve_place("", geo)[2] == "no start address"
    assert resolve_place("95, 10", geo)[2] == "coordinates out of range"

    # --- the report ------------------------------------------------------------
    rows = [s.to_report_row() for s in plan.stops]
    assert all(list(r) == ROUTE_REPORT_FIELDNAMES for r in rows)
    out = write_report(rows, os.path.join(tmp, "route.csv"))
    with open(out, encoding="utf-8-sig") as f:
        header = next(csv.reader(f))
    assert header == ROUTE_REPORT_FIELDNAMES

    # ===========================================================================
    # Code review regressions
    # ===========================================================================
    from datetime import timezone
    
    from skynamo_geo.route_engine import (
        PlanningData, RouteStop, _route_rep, RoutePlan,
    )
    from skynamo_geo.visit_due import min_gap_days
    
    
    def assert_consistent(p):
        """A stop marked planned always has a day; nothing planned is dayless."""
        for s in p.stops:
            if s.status == STATUS_RT_PLANNED:
                assert s.day is not None, ("planned with no day", s.rep_name, s.name)
    
    
    assert_consistent(plan)
    
    # --- 1. a cancelled build must not report un-routed reps as planned --------
    calls = {"n": 0}
    def cancel_after_first_rep():
        calls["n"] += 1
        return calls["n"] > 1                     # rep 1 routes, then cancel
    partial = build_route_plan(data, reps(), opts,
                               should_cancel=cancel_after_first_rep)
    assert partial.cancelled, "a cancelled build must say so"
    assert_consistent(partial)
    assert any("cancelled" in w.lower() for w in partial.warnings), partial.warnings
    assert plan.cancelled is False
    
    # --- 2. a repeat visit is never booked without the visit before it ---------
    twice = {"id": 501, "code": "T501", "name": "Twice", "assigned_users": [REP_A],
             "location": {"latitude": -26.09, "longitude": 28.03, "accuracy": 25}}
    once = {"id": 502, "code": "O502", "name": "Once", "assigned_users": [REP_A],
            "location": {"latitude": -26.11, "longitude": 28.06, "accuracy": 25}}
    first = RouteStop(REP_A, "Anna", twice)
    first.occurrence, first.earliest, first.due = 1, MONDAY, MONDAY
    first.mark(STATUS_RT_OVER_CAPACITY, "the week is full")    # dropped upstream
    second = RouteStop(REP_A, "Anna", twice)
    second.occurrence = 2
    second.earliest = second.due = MONDAY + timedelta(days=3)
    second.min_gap_days = 2
    other = RouteStop(REP_A, "Anna", once)
    other.occurrence, other.earliest, other.due = 1, MONDAY, MONDAY
    rp = RoutePlan("acme", opts, opts.dates())
    _route_rep(RepInput(REP_A, "Anna", (-26.10, 28.05)), [first, second, other],
               opts, opts.dates(), rp, lambda ev: None)
    assert other.status == STATUS_RT_PLANNED
    assert second.status != STATUS_RT_PLANNED, \
        "second visit booked although the first was not"
    assert second.day is None and "first" in second.notes.lower(), second.notes
    
    # --- 3 + 4. dates are read in the INSTANCE's time zone, both ways ----------
    # +10:00 is far from this PC's own zone, so using the PC's would show.
    TEN = timezone(timedelta(hours=10))
    
    
    class ZonedClient(FakeClient):
        def get_configuration(self, should_cancel=None):
            self.calls.append("configuration")
            return {"time_zone": {"utc_offset": "+10:00"}}, ""
    
        def fetch_interactions_page(self, page_number, should_cancel=None):
            self.calls.append(("interactions", page_number))
            # 20:00 UTC on the 1st is 06:00 on the 2nd at +10:00
            return ([{"id": 1, "customer_id": 1, "user_id": REP_A,
                      "is_visit": True, "date": "2026-10-01T20:00:00Z"}],
                    {"total_item_count": 1}, "")
    
    
    zoned, err = load_planning_data(ZonedClient(), today=TODAY)
    assert err == "", err
    assert zoned.tz == TEN, zoned.tz
    assert zoned.visits[(1, REP_A)] == [date(2026, 10, 2)], \
        f"history dated in the wrong zone: {zoned.visits[(1, REP_A)]}"
    
    # An open visit due 00:30 Monday at +10:00 is 14:30Z on the Sunday. Reading
    # the naive date would put it outside the week and plan a duplicate.
    zoned.open_visits = [{"id": 77, "customer_id": 1, "assigned_user_id": REP_A,
                          "due_date": f"{MONDAY - timedelta(days=1)}T14:30:00Z"}]
    zp = build_route_plan(zoned, [RepInput(REP_A, "Anna", (-26.10, 28.05))],
                          RouteOptions(MONDAY, n_days=5))
    one_c = [s for s in zp.stops if s.customer_id == 1]
    assert one_c and one_c[0].status == STATUS_RT_ALREADY, \
        [(s.status, s.notes) for s in one_c]
    # ...and the day's clock runs in the instance's zone too
    for day in zp.days:
        assert day.leave.utcoffset() == timedelta(hours=10), day.leave
    
    # --- 9. the history cache only matches what it was built for ---------------
    tmp2 = tempfile.mkdtemp(prefix="route_cache_")
    try:
        cache2 = os.path.join(tmp2, "h.json")
        load_planning_data(FakeClient(), cache_path=cache2, today=TODAY)
        # The fixture's busiest customer is twice a week, so the cache keeps
        # two visits per pair. Someone raises a customer to three a week the
        # same morning: two kept dates cannot answer that.
        frequencies.append(freq(2, REP_A, f=3))
        try:
            again_client = FakeClient()
            more, err = load_planning_data(again_client, cache_path=cache2,
                                           today=TODAY)
            walked = [c for c in again_client.calls if isinstance(c, tuple)]
            assert len(walked) > 1, "cache trimmed to 1 visit per pair was reused"
        finally:
            frequencies.pop()
        # A different time zone is a different set of dates. Same history,
        # same total - only the zone differs, so nothing else can miss.
        class TwoHoursClient(ZonedClient):
            def get_configuration(self, should_cancel=None):
                return {"time_zone": {"utc_offset": "+02:00"}}, ""
        at_two, _e = load_planning_data(TwoHoursClient(), cache_path=cache2,
                                        today=TODAY)
        assert at_two.visits[(1, REP_A)] == [date(2026, 10, 1)]  # 22:00 the 1st
        at_ten, _e = load_planning_data(ZonedClient(), cache_path=cache2,
                                        today=TODAY)
        assert at_ten.visits[(1, REP_A)] == [date(2026, 10, 2)], \
            "a cache dated in another time zone was reused"
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)
    
    # --- 10. one definition of the spacing between repeat visits ---------------
    assert min_gap_days(2, 1, "week") == 2
    assert min_gap_days(1, 1, "week") == 4
    for st in plan.stops:
        if st.frequency_label == "twice a week":
            assert st.min_gap_days == min_gap_days(2, 1, "week")
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# Cancel reaches the very first read, and is honoured straight after it: a
# 429 backoff on /configurations must not hold the Cancel button hostage.
class CancelDuringConfig(FakeClient):
    def __init__(self):
        super().__init__()
        self.cancelled = False

    def get_configuration(self, should_cancel=None):
        self.calls.append("configuration")
        assert callable(should_cancel), "the cancel predicate is passed down"
        self.cancelled = True              # the user clicks Cancel mid-wait
        return {}, "Cancelled"

    def fetch_users(self, should_cancel=None):
        assert callable(should_cancel), "the cancel predicate is passed down"
        return super().fetch_users()


fake = CancelDuringConfig()
_data, err = load_planning_data(fake, today=TODAY,
                                should_cancel=lambda: fake.cancelled)
assert err == "Cancelled", err
assert fake.calls == ["configuration"], f"read on after a cancel: {fake.calls}"


# A failed configuration read says why, not just "could not read (None)":
# "try again later" and "unreadable offset" ask different things of the user.
class ConfigRateLimited(FakeClient):
    def get_configuration(self, should_cancel=None):
        return {}, "HTTP 429: the server asked to wait 600 seconds before retrying"


rate_limited, err = load_planning_data(ConfigRateLimited(), today=TODAY)
assert err == "" and rate_limited.tz is None, err
assert any("HTTP 429" in w and "time zone" in w for w in rate_limited.warnings), \
    rate_limited.warnings


class ConfigUnreadable(FakeClient):
    def get_configuration(self, should_cancel=None):
        return {"time_zone": {"utc_offset": "sometime"}}, ""


unreadable, _err = load_planning_data(ConfigUnreadable(), today=TODAY)
assert any("'sometime'" in w for w in unreadable.warnings), unreadable.warnings

# The live probe's clean-up: only a 404 proves a deleted visit is gone. A
# timeout or a 500 reads back no visit too, and must not be reported as gone.
from diag_route_planning import deletion_state
assert deletion_state(None, 404) == "gone"
assert deletion_state({"id": 1}, 200) == "still there"
for status in (None, 429, 500, 503):
    assert deletion_state(None, status) == "unknown", status

print("All route engine tests passed")
