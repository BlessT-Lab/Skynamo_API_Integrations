"""Processing engine - UI-agnostic.

Three steps so any front-end can do check-then-preview-then-commit:
  0. verify_customers(...)   -> sorts customers into those to geocode and those
                                left out (no address / already located). No
                                network at all - not Skynamo, not the geocoder.
  1. geocode_customers(...)  -> builds Plans for the verified customers only
                                (geocodes, but writes nothing)
  2. write_locations(...)    -> PATCHes the approved Plans to Skynamo

Verification is its own step, finished before the geocoder is contacted, so a
large instance's skips are counted up front and never touch the provider: the
free OpenStreetMap service allows one request a second, which makes every
avoidable request an avoidable second.

Each reports progress via an on_progress(event) callback and can be aborted
via a should_cancel() predicate, so a GUI worker thread or the CLI can drive
them identically.
"""

from . import reports
from .config import (
    REPORT_FIELDNAMES, ROLE_CITY, ROLE_POSTCODE, ROLE_STREET,
    STATUS_GEOCODE_FAILED, STATUS_PENDING, STATUS_SKIPPED_HAS_COORDS,
    STATUS_SKIPPED_NO_ADDRESS, STATUS_UPDATED, STATUS_UPDATED_LOW_CONF,
    STATUS_UPDATE_FAILED, VERIFY_PROGRESS_EVERY,
)
from .customers import build_query, has_coordinates
from .geocoder import GeocodeError, GeocodeUnavailable
from .reports import summarize  # re-exported: callers use engine.summarize
from .reports import (  # shared; see reports.py
    never_cancel as _never_cancel, noop as _noop,
)


def _normalise_postcode(value):
    """Compare postcodes ignoring case and spaces (e.g. UK 'SW1A 1AA')."""
    return "".join((value or "").split()).upper()


def _validate_result(result, query, country):
    """Return a list of warnings if the match disagrees with the input.

    Compares the geocoded country against the requested country code and the
    geocoded postcode against any postcode the input supplied. A warning
    means the pin may be in the wrong place and should be reviewed.
    """
    warnings = []
    if country and result.country_code and \
            result.country_code.upper() != country.upper():
        warnings.append(
            f"country mismatch (input {country.upper()}, "
            f"matched {result.country_code.upper()})")
    input_postcode = (query.structured or {}).get("postalcode")
    if input_postcode and result.postcode and \
            _normalise_postcode(result.postcode) != _normalise_postcode(input_postcode):
        warnings.append(
            f"postcode mismatch (input {input_postcode}, "
            f"matched {result.postcode})")
    return warnings


class Plan:
    """One customer's geocoding outcome and intended write."""

    def __init__(self, customer):
        self.customer_id = customer.get("id")
        self.code = customer.get("code", "")
        self.name = customer.get("name", "")
        self.address = ""
        self.result = None          # GeocodeResult, or None
        self.status = ""            # a STATUS_* value
        self.low_confidence = False
        self.notes = ""
        # Whether write_locations should PATCH this plan. Defaults on only for
        # rows that actually produced coordinates; the GUI may toggle it.
        self.include = False

    @property
    def writable(self):
        """A plan can be written if it has coordinates and isn't a skip/failure."""
        return self.result is not None and self.status in (
            STATUS_PENDING, STATUS_UPDATED, STATUS_UPDATED_LOW_CONF)

    @property
    def lat(self):
        return self.result.lat if self.result else ""

    @property
    def lng(self):
        return self.result.lng if self.result else ""

    @property
    def accuracy(self):
        return self.result.accuracy if self.result else ""

    @property
    def precision(self):
        return self.result.precision if self.result else ""

    def to_report_row(self):
        return {
            "customer_id": self.customer_id, "code": self.code,
            "name": self.name, "status": self.status,
            "address_used": self.address, "latitude": self.lat,
            "longitude": self.lng, "accuracy": self.accuracy,
            "match_precision": self.precision, "notes": self.notes,
        }


# A query needs one of these to be an address. A country or province alone
# "geocodes" to the middle of the country - a pin worth nothing, for a request.
_PLACEABLE_ROLES = (ROLE_STREET, ROLE_CITY, ROLE_POSTCODE)
NOTE_HAS_COORDS = "Already has coordinates"
NOTE_NO_ADDRESS = "No address"
NOTE_TOO_VAGUE = "Only a country or province - not enough to place a pin"


class Verification:
    """What verify_customers found: who to geocode, and who is left out."""

    def __init__(self, total):
        self.total = total
        self.to_geocode = []     # (customer, AddressQuery), in input order
        self.omitted = []        # Plans with a skip status and a reason
        self.cancelled = False

    def counts(self):
        """{status: n} for the left-out customers."""
        return summarize(self.omitted)

    def summary(self):
        """One line for a log or a terminal, e.g. for 175,000 customers."""
        counts = self.counts()
        no_address = counts.get(STATUS_SKIPPED_NO_ADDRESS, 0)
        located = counts.get(STATUS_SKIPPED_HAS_COORDS, 0)
        return (f"Checked {self.total:,} customers: {len(self.to_geocode):,} "
                f"to geocode, {no_address:,} without a usable address, "
                f"{located:,} already have coordinates.")


def verify_customers(customers, field_roles, replace_existing=False,
                     on_progress=_noop, should_cancel=_never_cancel):
    """Sort customers into those to geocode and those left out. NO network.

    Left out, each as a Plan with a reason (for the report, not the preview):
    - already has coordinates, unless replace_existing;
    - no usable address from the mapped fields - empty, or only a country or
      province.
    Runs to completion before anything contacts the geocoder; the caller
    starts geocoding only from a finished Verification (check .cancelled).
    """
    verification = Verification(len(customers))
    for index, customer in enumerate(customers, 1):
        if index % VERIFY_PROGRESS_EVERY == 0 or index == verification.total:
            if should_cancel():
                verification.cancelled = True
                break
            on_progress({"phase": "verify", "index": index,
                         "total": verification.total, "name": "",
                         "status": "", "message": ""})
        if not replace_existing and has_coordinates(customer):
            verification.omitted.append(
                _left_out(customer, STATUS_SKIPPED_HAS_COORDS, NOTE_HAS_COORDS))
            continue
        query = build_query(customer, field_roles)
        if not query.text:
            verification.omitted.append(
                _left_out(customer, STATUS_SKIPPED_NO_ADDRESS, NOTE_NO_ADDRESS))
        elif not any(query.structured.get(r) for r in _PLACEABLE_ROLES):
            verification.omitted.append(_left_out(
                customer, STATUS_SKIPPED_NO_ADDRESS, NOTE_TOO_VAGUE, query.text))
        else:
            verification.to_geocode.append((customer, query))
    return verification


def _left_out(customer, status, notes, address=""):
    plan = Plan(customer)
    plan.status, plan.notes, plan.address = status, notes, address
    return plan


def geocode_customers(geocoder, verification, country=None,
                      on_progress=_noop, should_cancel=_never_cancel):
    """Geocode the verified customers into Plans. Performs NO writes.

    verification: a finished verify_customers() result. Only its to_geocode
    customers are sent to the geocoder; the left-out ones are not touched and
    not returned (they are in verification.omitted).

    Raises GeocodeError on fatal provider problems (bad key/quota) so the
    caller can stop the whole run rather than failing every row.
    """
    if verification.cancelled:
        raise ValueError("verification did not finish - nothing to geocode")
    plans = []
    total = len(verification.to_geocode)
    for index, (customer, query) in enumerate(verification.to_geocode, 1):
        if should_cancel():
            break
        plan = Plan(customer)
        plan.address = query.text
        try:
            result = geocoder.geocode(query, country=country)
            unanswered = ""
        except GeocodeUnavailable as exc:   # this one only; carry on
            result, unanswered = None, str(exc)
        if unanswered:
            plan.status = STATUS_GEOCODE_FAILED
            plan.notes = (f"{unanswered} - not saved, so Preview again to "
                          f"retry it")
        elif result is None:
            plan.status = STATUS_GEOCODE_FAILED
            plan.notes = "Address could not be geocoded"
        else:
            warnings = _validate_result(result, query, country)
            plan.result = result
            plan.low_confidence = result.is_low_confidence or bool(warnings)
            plan.status = STATUS_PENDING
            plan.include = True
            note_parts = [f"Match: '{result.formatted_address}'"]
            if result.partial_match:
                note_parts.append("partial match")
            note_parts.extend(warnings)
            if plan.low_confidence:
                note_parts.append("LOW CONFIDENCE - review manually")
            plan.notes = "; ".join(note_parts)

        plans.append(plan)
        on_progress({
            "phase": "geocode", "index": index, "total": total,
            "name": plan.name, "status": plan.status, "message": plan.notes,
        })
    return plans


def write_locations(client, plans, on_progress=_noop,
                    should_cancel=_never_cancel):
    """PATCH the approved (include + writable) plans to Skynamo.

    Updates each plan's status/notes in place and returns report rows for
    every plan (so skips and failures are recorded too).
    """
    to_write = [p for p in plans if p.include and p.writable]
    total = len(to_write)
    written = 0
    for plan in to_write:
        if should_cancel():
            break
        written += 1
        try:
            ok, error = client.update_location(
                plan.customer_id, plan.result.lat, plan.result.lng,
                accuracy=plan.result.accuracy,
                is_approximate=plan.low_confidence)
        except Exception as exc:  # network etc. - record, keep going
            ok, error = False, str(exc)

        if ok:
            plan.status = (STATUS_UPDATED_LOW_CONF if plan.low_confidence
                           else STATUS_UPDATED)
        else:
            plan.status = STATUS_UPDATE_FAILED
            plan.notes = (plan.notes + "; " if plan.notes else "") + error

        on_progress({
            "phase": "write", "index": written, "total": total,
            "name": plan.name, "status": plan.status,
            "message": plan.notes,
        })
    return [p.to_report_row() for p in plans]


def write_report(report_rows, path, fieldnames=REPORT_FIELDNAMES):
    """Write the report rows to a CSV at path (defaults to the geo columns)."""
    return reports.write_report(report_rows, path, fieldnames)
