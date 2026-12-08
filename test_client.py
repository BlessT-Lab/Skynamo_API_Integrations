"""Offline tests for SkynamoClient - the module that actually writes to the
Public API, and the one that had no coverage at all until a live run failed.

Every request is intercepted by a fake session, so this asserts the exact
bodies and URLs we put on the wire without any network or credentials. The bug
these exist to prevent: the engine tests use a fake client that accepts
whatever it is handed and always says OK, so a wrong request body passes every
one of them and only fails against a real instance.
"""

import base64
import hashlib
import json

import requests

from datetime import date

from skynamo_geo.client import (
    CANCELLED, QUOTA_EXHAUSTED, SkynamoClient, is_quota_exhausted, content_hash_b64, create_date_filter,
)
from skynamo_geo.config import (
    API_BASE, FILE_HASH_ALGORITHM, PAGE_SIZE, PUBLIC_API_BACKOFF_SECONDS,
    PUBLIC_API_MAX_RETRIES, PUBLIC_API_WAIT_SLICE,
)


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=None, headers=None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._body = body
        self.text = text if text is not None else json.dumps(body or {})
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


class FakeSession:
    """Records every call; returns queued responses (or a default 200)."""

    def __init__(self, responses=None, raise_on=None):
        self.headers = {}
        self.calls = []            # (method, url, kwargs)
        self.responses = list(responses or [])
        self.raise_on = raise_on or set()

    def _record(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if method in self.raise_on:
            raise requests.RequestException("network down")
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse(200, {"data": [{"id": "guid-1"}]})

    def get(self, url, **kwargs):
        return self._record("get", url, **kwargs)

    def post(self, url, **kwargs):
        return self._record("post", url, **kwargs)

    def patch(self, url, **kwargs):
        return self._record("patch", url, **kwargs)


def make_client(session):
    client = SkynamoClient("acme", "secret-key")
    client.session = session
    return client


def body_of(call):
    return call[2]["json"]


# ---------------------------------------------------------------------------
# attach_files - the product patch that failed against a live instance
# ---------------------------------------------------------------------------

# Identified by id when known. ProductPatch declares id required, and patching
# by code alone was rejected live while the id-keyed customer patch succeeded.
s = FakeSession()
ok, err = make_client(s).attach_files("ABC", ["g1", "g2"], product_id=7)
assert ok and err == "", (ok, err)
method, url, _kw = s.calls[0]
assert method == "patch"
assert url == f"{API_BASE}/products", url      # collection endpoint, not /{id}
sent = body_of(s.calls[0])
assert isinstance(sent, list) and len(sent) == 1, sent
assert sent[0]["id"] == 7, sent
assert sent[0]["files"] == ["g1", "g2"], sent
assert "code" not in sent[0], "id alone keys the patch, mirroring update_location"

# Falls back to code only when the product has no id at all.
s = FakeSession()
make_client(s).attach_files("A/B", ["g1"])
sent = body_of(s.calls[0])
assert sent == [{"code": "A/B", "files": ["g1"]}], sent

# id=0 is a real id, not "missing" - a falsy check here would silently fall back.
s = FakeSession()
make_client(s).attach_files("ZERO", [], product_id=0)
assert body_of(s.calls[0])[0]["id"] == 0, body_of(s.calls[0])

# GUIDs go out as strings: Product.files items are declared strings while
# File.id (what POST /files returns) is declared an integer.
s = FakeSession()
make_client(s).attach_files("ABC", [11, "g2", 12], product_id=1)
assert body_of(s.calls[0])[0]["files"] == ["11", "g2", "12"], body_of(s.calls[0])

# An empty list is sent as-is: that is how an image is detached.
s = FakeSession()
make_client(s).attach_files("ABC", [], product_id=1)
assert body_of(s.calls[0])[0]["files"] == []

# A rejection reports the status, the body, and which key we patched by.
s = FakeSession([FakeResponse(400, None, text="id is required")])
ok, err = make_client(s).attach_files("ABC", ["g1"], product_id=9)
assert ok is False
assert "400" in err and "id is required" in err and "patched by id" in err, err

s = FakeSession([FakeResponse(400, None, text="nope")])
ok, err = make_client(s).attach_files("ABC", ["g1"])
assert "patched by code" in err, err

# A network error is returned, not raised - attach_files was the only writer
# without this guard, so a blip aborted the whole run instead of one product.
s = FakeSession(raise_on={"patch"})
ok, err = make_client(s).attach_files("ABC", ["g1"], product_id=1)
assert ok is False and "Connection error" in err, err

# ---------------------------------------------------------------------------
# update_location - the write path that already worked; pin its shape
# ---------------------------------------------------------------------------
s = FakeSession()
ok, err = make_client(s).update_location(42, -33.9, 18.4, accuracy=1000,
                                         is_approximate=True)
assert ok and err == ""
method, url, _kw = s.calls[0]
assert method == "patch" and url == f"{API_BASE}/customers", url
sent = body_of(s.calls[0])
assert sent[0]["id"] == 42
assert sent[0]["location"] == {"latitude": -33.9, "longitude": 18.4,
                               "accuracy": 1000, "is_approximate": True}, sent

s = FakeSession([FakeResponse(403, None, text="denied")])
ok, err = make_client(s).update_location(1, 0.0, 0.0)
assert ok is False and "403" in err and "denied" in err

# ---------------------------------------------------------------------------
# upload_file - POST /files, and the GUID we read back out
# ---------------------------------------------------------------------------
s = FakeSession([FakeResponse(200, {"data": [{"id": "guid-abc"}]})])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==")
assert guid == "guid-abc" and err == "", (guid, err)
method, url, _kw = s.calls[0]
assert method == "post" and url == f"{API_BASE}/files", url
# content_hash is REQUIRED even though FilePost does not list it as required:
# without it a live instance answers "F002: Content hash is required." and
# every single upload fails.
sent = body_of(s.calls[0])
assert set(sent) == {"filename", "content", "content_hash"}, sent
assert sent["filename"] == "ABC.png" and sent["content"] == "Ym9keQ=="
expected = base64.b64encode(
    hashlib.new(FILE_HASH_ALGORITHM, b"body").digest()).decode("ascii")
assert sent["content_hash"] == expected, (sent["content_hash"], expected)
# ...and it is the hash of the decoded bytes, not of the base64 text
assert sent["content_hash"] != base64.b64encode(
    hashlib.new(FILE_HASH_ALGORITHM, b"Ym9keQ==").digest()).decode("ascii")

# transaction_id is what links an uploaded file to the product that will
# reference it. Without it the guid never resolves - GET /files/{guid} 404s and
# the patch answers "P023: File guid ... not found".
s2 = FakeSession([FakeResponse(200, {"data": [{"id": "g"}]})])
make_client(s2).upload_file("ABC.png", "Ym9keQ==", transaction_id=99)
assert body_of(s2.calls[0])["transaction_id"] == 99, body_of(s2.calls[0])

s2 = FakeSession()
make_client(s2).attach_files("ABC", ["g1"], product_id=7, transaction_id=99)
assert body_of(s2.calls[0])[0]["transaction_id"] == 99, body_of(s2.calls[0])

# Omitted when there is none, rather than sent as null - it is the mechanism
# for NEW files, and a detach re-patches an existing list.
s2 = FakeSession([FakeResponse(200, {"data": [{"id": "g"}]})])
make_client(s2).upload_file("ABC.png", "Ym9keQ==")
assert "transaction_id" not in body_of(s2.calls[0])
s2 = FakeSession()
make_client(s2).attach_files("ABC", ["g1"], product_id=7)
assert "transaction_id" not in body_of(s2.calls[0])[0]

# A caller that already has the bytes can pass the hash in, and it is used
# verbatim rather than recomputed.
s = FakeSession([FakeResponse(200, {"data": [{"id": "g"}]})])
make_client(s).upload_file("ABC.png", "Ym9keQ==", content_hash="PRECOMPUTED")
assert body_of(s.calls[0])["content_hash"] == "PRECOMPUTED"

# The helper is base64 of the digest of the raw bytes.
assert content_hash_b64(b"body") == expected
assert content_hash_b64(b"") == base64.b64encode(
    hashlib.new(FILE_HASH_ALGORITHM, b"").digest()).decode("ascii")

# Failure modes all report rather than raise.
s = FakeSession([FakeResponse(413, None, text="too large")])
guid, err = make_client(s).upload_file("big.png", "Ym9keQ==")
assert guid is None and "413" in err and "too large" in err

s = FakeSession([FakeResponse(200, None, text="<html>not json</html>")])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==")
assert guid is None and "Malformed response" in err, err

s = FakeSession([FakeResponse(200, {"data": []})])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==")
assert guid is None and "No file GUID" in err, err

s = FakeSession(raise_on={"post"})
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==")
assert guid is None and "Connection error" in err, err

# Content that is not valid base64 is reported, never raised: hashing it means
# decoding it, and an exception here would abort the run instead of one image.
s = FakeSession()
guid, err = make_client(s).upload_file("ABC.png", "x")
assert guid is None and "Could not hash the file content" in err, err
assert s.calls == [], "nothing should be sent if the content cannot be hashed"

# A caller-supplied hash skips the decode entirely, so the same content is fine.
s = FakeSession([FakeResponse(200, {"data": [{"id": "g"}]})])
guid, err = make_client(s).upload_file("ABC.png", "x", content_hash="H")
assert guid == "g" and err == "", (guid, err)

# ---------------------------------------------------------------------------
# test_connection - auth failures are named as such
# ---------------------------------------------------------------------------
s = FakeSession([FakeResponse(401, None, text="nope")])
ok, msg = make_client(s).test_connection()
assert ok is False and "Authentication failed" in msg, msg

s = FakeSession([FakeResponse(200, {"data": []})])
ok, msg = make_client(s).test_connection()
assert ok is True and msg == "Connected."

# Credentials go in headers, and are not in any URL or body.

# ---------------------------------------------------------------------------
# Route-planning reads: (value, error), never raise
# ---------------------------------------------------------------------------

def page(items, total=None):
    body = {"data": items}
    if total is not None:
        body["page"] = {"total_item_count": total}
    return FakeResponse(200, body)


def params_of(call):
    return call[2].get("params") or {}


# The filter string is exact: one predicate, ISO date, no space after the comma.
assert create_date_filter(date(2026, 4, 9)) == \
    '["greater_than_equals(create_date,2026-04-09)"]'

# Paging: a full page then a short one; page_number advances, page_size is max.
full = [{"id": i} for i in range(PAGE_SIZE)]
short = [{"id": PAGE_SIZE + i} for i in range(5)]
s = FakeSession([page(full), page(short)])
users, err = make_client(s).fetch_users()
assert err == "" and len(users) == PAGE_SIZE + 5, (err, len(users))
assert [params_of(c)["page_number"] for c in s.calls] == [1, 2]
assert all(params_of(c)["page_size"] == PAGE_SIZE for c in s.calls)
assert s.calls[0][1] == f"{API_BASE}/users"
assert "filters" not in params_of(s.calls[0]), "/users takes no filters"

# Stops once total_item_count is reached, without asking for an empty page.
s = FakeSession([page(full, total=PAGE_SIZE)])
_items, err = make_client(s).fetch_visit_frequencies()
assert err == "" and len(s.calls) == 1, len(s.calls)

# A row inserted mid-walk shifts the next page by one; de-duplicate by id.
s = FakeSession([page(full), page([{"id": PAGE_SIZE - 1}, {"id": 999}])])
items, _err = make_client(s).fetch_visit_frequencies()
assert sum(1 for i in items if i["id"] == PAGE_SIZE - 1) == 1
assert len(items) == PAGE_SIZE + 1

# An error mid-walk returns what was read so far, plus the reason.
s = FakeSession([page(full), FakeResponse(500, None, text="boom")])
items, err = make_client(s).fetch_users()
assert len(items) == PAGE_SIZE and "500" in err, err

# Cancel is honoured between pages.
s = FakeSession([page(full), page(short)])
calls = {"n": 0}
def cancel_after_first():
    calls["n"] += 1
    return calls["n"] > 1
items, err = make_client(s).fetch_visit_frequencies(
    should_cancel=cancel_after_first)
assert err == "Cancelled" and len(items) == PAGE_SIZE

# 429 backs off for Retry-After seconds, then succeeds.
slept = []
s = FakeSession([FakeResponse(429, None, text="slow down",
                              headers={"Retry-After": "7"}),
                 page(short)])
items, err = make_client(s).fetch_users(sleep=slept.append)
assert err == "" and len(items) == 5 and sum(slept) == 7.0, (err, slept)
# ...in slices, so a cancel is noticed while waiting.
assert max(slept) <= PUBLIC_API_WAIT_SLICE, slept

# ...and gives up after the retry cap rather than looping forever.
slept = []
s = FakeSession([FakeResponse(503, None, text="busy")
                 for _ in range(PUBLIC_API_MAX_RETRIES + 1)])
items, err = make_client(s).fetch_users(sleep=slept.append)
assert "503" in err and len(s.calls) == PUBLIC_API_MAX_RETRIES + 1, (err, s.calls)
assert sum(slept) == sum(PUBLIC_API_BACKOFF_SECONDS * 2 ** i
                         for i in range(PUBLIC_API_MAX_RETRIES)), slept

# A Retry-After beyond the cap is reported, not slept through: an hour's wait
# would freeze the run and its Cancel button.
slept = []
s = FakeSession([FakeResponse(429, None, text="later",
                              headers={"Retry-After": "3600"}), page(short)])
items, err = make_client(s).fetch_users(sleep=slept.append)
assert slept == [] and len(s.calls) == 1, slept
assert "429" in err and "3600" in err, err

# Cancel during a backoff wait stops it - and the walk - promptly.
slept = []
s = FakeSession([FakeResponse(429, None, text="slow down",
                              headers={"Retry-After": "30"}), page(short)])
items, info, err = make_client(s).fetch_interactions_page(
    1, sleep=slept.append, should_cancel=lambda: len(slept) >= 2)
assert err == "Cancelled" and len(s.calls) == 1, (err, s.calls)
assert sum(slept) <= 2 * PUBLIC_API_WAIT_SLICE, slept

# Network errors are returned, not raised.
s = FakeSession(raise_on={"get"})
items, err = make_client(s).fetch_users()
assert items == [] and "Connection error" in err

# Scheduled visits send exactly the create_date filter and nothing else.
s = FakeSession([page(short)])
make_client(s).fetch_scheduled_visits(created_since=date(2026, 4, 9))
assert s.calls[0][1] == f"{API_BASE}/scheduledvisits"
assert params_of(s.calls[0])["filters"] == \
    '["greater_than_equals(create_date,2026-04-09)"]'
s = FakeSession([page(short)])
make_client(s).fetch_scheduled_visits()
assert "filters" not in params_of(s.calls[0])

# Interactions: one page per call, never a filter (the API takes none).
s = FakeSession([page(short, total=1234)])
items, info, err = make_client(s).fetch_interactions_page(7)
assert err == "" and len(items) == 5 and info["total_item_count"] == 1234
assert params_of(s.calls[0]) == {"page_number": 7, "page_size": PAGE_SIZE}

# Configuration arrives bare or in an envelope; both read the same.
for body in ({"time_zone": {"utc_offset": "+02:00"}},
             {"data": {"time_zone": {"utc_offset": "+02:00"}}},
             {"data": [{"time_zone": {"utc_offset": "+02:00"}}]}):
    s = FakeSession([FakeResponse(200, body)])
    cfg, err = make_client(s).get_configuration()
    assert err == "" and cfg["time_zone"]["utc_offset"] == "+02:00", body

# A single visit reports its status, so "gone" is distinguishable.
s = FakeSession([FakeResponse(404, None, text="not found")])
visit, err, status = make_client(s).get_scheduled_visit(55)
assert visit is None and status == 404 and s.calls[0][1].endswith("/55")
s = FakeSession([FakeResponse(200, {"data": [{"id": 55}]})])
visit, err, status = make_client(s).get_scheduled_visit(55)
assert visit == {"id": 55} and status == 200

# ---------------------------------------------------------------------------
# Writes under parallel uploads: a 429 is waited out, not reported as a failure
# ---------------------------------------------------------------------------
OK_FILE = FakeResponse(200, {"data": [{"id": "g9"}]})

# POST /files: 429 -> wait Retry-After -> retried, same body both times.
slept = []
s = FakeSession([FakeResponse(429, None, text="slow down",
                              headers={"Retry-After": "3"}), OK_FILE])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==",
                                       transaction_id=5, sleep=slept.append)
assert (guid, err) == ("g9", ""), (guid, err)
assert len(s.calls) == 2 and sum(slept) == 3.0, (s.calls, slept)
assert body_of(s.calls[0]) == body_of(s.calls[1])

# ...but a 503 is NOT retried for an upload: we cannot tell whether the file
# was stored, and a second copy under the same transaction is not worth it.
s = FakeSession([FakeResponse(503, None, text="busy"), OK_FILE])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==", sleep=slept.append)
assert guid is None and "503" in err and len(s.calls) == 1, (err, s.calls)

# A cancel while waiting returns CANCELLED (the engine leaves the image
# pending) and sends nothing more.
slept = []
s = FakeSession([FakeResponse(429, None, headers={"Retry-After": "30"}), OK_FILE])
guid, err = make_client(s).upload_file(
    "ABC.png", "Ym9keQ==", sleep=slept.append,
    should_cancel=lambda: len(slept) >= 1)
assert guid is None and err == CANCELLED and len(s.calls) == 1, (err, s.calls)

# The retry cap still applies.
s = FakeSession([FakeResponse(429, None, text="slow down")
                 for _ in range(PUBLIC_API_MAX_RETRIES + 1)])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==",
                                       sleep=lambda _s: None)
assert guid is None and "429" in err
assert len(s.calls) == PUBLIC_API_MAX_RETRIES + 1

# PATCH /products: both 429 and 503 are retried - it sets the whole list, so
# sending it twice is harmless.
for busy in (429, 503):
    slept = []
    s = FakeSession([FakeResponse(busy, None, text="busy"),
                     FakeResponse(200, {"data": []})])
    ok, err = make_client(s).attach_files("ABC", ["g1"], product_id=7,
                                          transaction_id=5, sleep=slept.append)
    assert ok and err == "" and len(s.calls) == 2, (busy, err, s.calls)
    assert body_of(s.calls[0]) == body_of(s.calls[1])
    assert sum(slept) == PUBLIC_API_BACKOFF_SECONDS, slept

# ...and a wait beyond the cap is reported, not slept through.
s = FakeSession([FakeResponse(429, None, headers={"Retry-After": "3600"})])
ok, err = make_client(s).attach_files("ABC", ["g1"], product_id=7,
                                      sleep=lambda _s: None)
assert not ok and "3600" in err and len(s.calls) == 1, err

# --- The key's daily call limit (API Gateway: 429 {"message":"Limit Exceeded"})
LIMIT = FakeResponse(429, {"message": "Limit Exceeded"})
THROTTLE = FakeResponse(429, {"message": "Too Many Requests"})
assert is_quota_exhausted(LIMIT)
assert is_quota_exhausted(FakeResponse(403, {"message": "Limit Exceeded"}))
assert not is_quota_exhausted(THROTTLE)
assert not is_quota_exhausted(FakeResponse(403, {"message": "Forbidden"}))
assert not is_quota_exhausted(FakeResponse(200, {"message": "Limit Exceeded"}))

# Never retried - it stays spent until tomorrow - and reported as itself, for
# uploads, patches and reads alike.
slept = []
s = FakeSession([LIMIT, OK_FILE])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==",
                                       sleep=slept.append)
assert (guid, err) == (None, QUOTA_EXHAUSTED) and len(s.calls) == 1, err
assert slept == []
s = FakeSession([LIMIT])
ok, err = make_client(s).attach_files("ABC", ["g1"], product_id=7,
                                      sleep=slept.append)
assert (ok, err) == (False, QUOTA_EXHAUSTED) and len(s.calls) == 1
s = FakeSession([LIMIT])
body, err, status = make_client(s)._get("/products", sleep=slept.append)
assert err == QUOTA_EXHAUSTED and status == 429 and slept == []
# ...while an ordinary throttle is still waited out.
s = FakeSession([THROTTLE, OK_FILE])
guid, err = make_client(s).upload_file("ABC.png", "Ym9keQ==",
                                       sleep=slept.append)
assert (guid, err) == ("g9", "") and len(s.calls) == 2

# Connecting with a spent key says so, rather than "check your API key".
s = FakeSession([LIMIT])
ok, message = make_client(s).test_connection()
assert not ok and "daily call limit" in message, message

client = SkynamoClient("acme", "secret-key")
assert client.session.headers["X-API-CLIENT"] == "acme"
assert client.session.headers["X-API-KEY"] == "secret-key"
client.set_api_key("second-key")
assert client.session.headers["X-API-KEY"] == "second-key"
assert client.session.headers["X-API-CLIENT"] == "acme"

# try_api_key: a refused key is never left in place.
s = FakeSession([FakeResponse(401, {"message": "Unauthorized"})])
c = make_client(s)
s.headers["X-API-KEY"] = "first-key"
ok, message = c.try_api_key("typo-key")
assert not ok and s.headers["X-API-KEY"] == "first-key", message
s = FakeSession([LIMIT])
c = make_client(s)
s.headers["X-API-KEY"] = "first-key"
ok, message = c.try_api_key("also-spent")
assert not ok and "daily call limit" in message
assert s.headers["X-API-KEY"] == "first-key"
s = FakeSession([FakeResponse(200, {"data": []})])
c = make_client(s)
s.headers["X-API-KEY"] = "first-key"
assert c.try_api_key("  fresh-key ")[0] and s.headers["X-API-KEY"] == "fresh-key"
assert c.try_api_key("")[0] is False and len(s.calls) == 1   # no call spent

print("All client tests passed")
