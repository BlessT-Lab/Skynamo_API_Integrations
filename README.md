# Skynamo Toolkit

A desktop + CLI tool for bulk operations and reporting against a Skynamo instance.
Each data-changing feature has a **preview step** so you approve results before
anything is committed:

1. **Customer geolocation** — fills in customer **latitude/longitude** by geocoding
   their address fields via **OpenStreetMap (Nominatim)** (free, no API key).
2. **Product image import** — matches local image files to products by the **product
   code** in the filename and uploads them, with an optional *replace existing* mode
   and a separate tab for **viewing and removing** images already on a product.
3. **Reporting** — extracts business data from Skynamo's **Reporting API** into a
   local SQLite store, using bookmark deltas so you never re-pull what you already
   have. See [§12](#12-reporting).
4. **Dashboards** — builds a self-contained, shareable **HTML dashboard** from that
   store. See [§13](#13-dashboards).

The desktop GUI has a tab per feature (five tabs). The CLI covers geolocation,
image import and image management; Reporting and Dashboards are GUI-only.

> **This tool talks to two different Skynamo APIs.** Features 1–2 use the **Public
> API** (`api.skynamo.me/v1`, API-key auth, included in your subscription). Feature 3
> uses the **Reporting API** (`analytics-api.svc.skynamo.me`, OAuth2 client
> credentials, read-only, and a **paid add-on**). They are separate products with
> separate credentials — [§12.1](#121-how-it-differs-from-the-public-api) explains why
> that matters.

---

## 1. What it does (end to end)

1. **Connect** to a Skynamo instance with an instance name + Skynamo API key.
2. **Fetch** all customers (paginated). **Inactive customers are skipped** —
   only customers with the top-level `active` flag set are processed.
3. **Map** custom fields as the address source and **tag each with its role**
   (street / city / state / postcode / country / other) — field names differ per
   instance, so the user chooses. Roles drive a structured, correctly-ordered
   query; junk values ("0", "N/A", blanks) are stripped.
4. **Check** every customer before anything is looked up — no network. A
   customer with no usable address (no fields filled, or only a country or
   province) is left out, and so is one that already has coordinates unless
   *Replace existing* is ticked. The log shows the counts; the report CSV lists
   each left-out customer with the reason.
5. **Geocode** the customers that passed the check via OpenStreetMap/Nominatim
   (free, no key, ~1 address/second). OpenStreetMap is first contacted here, not
   at Connect. Every answer is saved on this PC as it arrives, so **cancelling
   loses nothing**: Preview again and the customers already looked up are
   answered instantly from the saved answers, and the lookups carry on where
   they stopped. A lookup OpenStreetMap did not answer is not saved; it is
   marked failed and retried on the next Preview. It uses the role components for a structured search
   (much more accurate than a free-form string) and keeps the most precise of
   several candidates.
6. **Preview** the results (coordinates, precision, confidence) — *no writes
   yet*. The table shows only customers that were looked up.
7. **Write** the approved rows back to Skynamo via `PATCH /customers`.
8. **Report** a console/table summary + a CSV, including customers left out by
   the check and low-confidence matches flagged for manual review.

---

## 2. Project layout

```
GeoLocation_Script/
  skynamo_geo/              # UI-agnostic core (reusable by any front-end)
    __init__.py
    config.py               # constants: URLs, page size, accuracy map, statuses, image rules
    client.py               # SkynamoClient: connect, fetch customers/products, update_location, upload_file, get_file, attach_files
    geocoder.py             # Geocoder base + NominatimGeocoder, GeocodeResult/Error
    geocode_cache.py        # lookup cache: a cancelled Preview is never lost
    customers.py            # address helpers (build_query/clean_value/collect/has_coordinates)
    products.py             # image helpers (filename parsing, code escaping, matching, format sniff)
    engine.py               # geocode_customers + write_locations + report (geolocation core)
    image_engine.py         # scan_images + upload_images + list_attached_images + delete_selected_images (product-image core)
    image_shrink.py         # shrinks photos over 1.5 MB before upload (the file is not changed)
    reports.py              # shared summarize() + write_report() used by every engine
    reporting_config.py     # Reporting API registry: endpoints, periods, rate limits, entities
    reporting_client.py     # ReportingClient: OAuth2 token cache, per-period throttle, filter builder
    report_store.py         # ReportStore: SQLite schema/upsert/bookmarks/run history
    report_engine.py        # plan_extract + run_extract (reporting core)
    dashboard.py            # build_dashboard -> one self-contained HTML file
    settings.py             # non-secret config JSON (no credentials stored)
  gui.py                    # CustomTkinter desktop app, a tab per feature (entry point for the .exe)
  skynamo_geolocation.py    # CLI front-end: geo / images / manage (thin wrapper over the engines)
  build.bat                 # PyInstaller -> dist/SkynamoGeo.exe
  requirements.txt          # runtime deps
  requirements-build.txt    # build-only deps (pyinstaller)
  test_engine.py            # geolocation engine smoke tests (mocked client + geocoder)
  test_geocoder.py          # OSM precision mapping + query building (offline)
  test_products.py          # image filename parsing/escaping/matching (offline)
  test_client.py            # Public API request bodies (fake session, offline)
  test_image_engine.py      # image engine preview/commit (mocked client, offline)
  test_image_shrink.py      # shrinking photos over 1.5 MB before upload (offline)
  test_cli_images.py        # CLI image flows: scripted prompts, fake client (offline)
  test_reporting_client.py  # OAuth/token/throttle/filter building (fake session, offline)
  test_report_store.py      # SQLite schema/upsert/bookmarks (in-memory, offline)
  test_report_engine.py     # extract plan/run (fake client, offline)
  test_dashboard.py         # HTML dashboard render + escaping (offline)
  test_diag_redaction.py    # asserts the auth diagnostic leaks no secrets (offline)
  test_gui_smoke.py         # builds the GUI (all five tabs) without interaction
  diag_reporting_auth.py    # diagnose a Reporting API auth failure (read-only)
  live_check_reporting.py   # verify entity payloads against the registry (read-only)
  skynamo_swagger.json      # downloaded Skynamo API spec (reference only)
  docs/                     # Skynamo API knowledge articles (see section 5)
  README.md                 # this file
```

**Design principle:** the core in `skynamo_geo/` knows nothing about any UI.
Both the GUI and the CLI call the same `engine` functions, so behaviour stays
identical and new front-ends (or a future web/scheduled runner) can reuse it.

---

## 3. Running it

### GUI (recommended for end users)
```
py -m pip install -r requirements.txt
py gui.py
```
The window has a tab per feature. **Customer Geolocation**: **Connect & Load
Customers** → tick address field(s) → **Preview (geocode only)** → review/untick
rows → **Write Selected to Skynamo** → **Save Report CSV**. **Product Images**:
**Connect & Load Products** → **Choose folder…** (optionally tick *Replace
existing images*) → **Preview (match only)** → review/untick rows → **Upload
Selected to Skynamo** → **Save Report CSV**. **Manage Images** (reuses the
Product Images connection): type a product code → **Load Images** → tick images →
**Remove Selected from Product** → **Save Report CSV**. Each tab has a **Cancel**
button; work happens on a background thread so the window never freezes.

The GUI uses a dark theme built on a `#1a1a1a` (rgb 26,26,26) background with
card-style panels; the palette constants live at the top of `gui.py`.

### CLI
```
py -m pip install -r requirements.txt
py skynamo_geolocation.py
```
Starts with a menu of three features; interactive prompts then mirror the
equivalent GUI steps, including the preview-before-commit confirmation and the
CSV report (written to the current directory).

Pass the feature name to skip the menu:
```
py skynamo_geolocation.py geo       # geocode customer addresses
py skynamo_geolocation.py images    # upload product images from a folder
py skynamo_geolocation.py manage    # list / remove images on one product
py skynamo_geolocation.py --help
```
Reporting and Dashboards are GUI-only — the reporting engine is UI-agnostic, so
a CLI flow is possible, but the extract is long-running and rate-limited enough
that the tabbed UI with a progress bar and cancel is the better fit.

### Standalone .exe (no Python on the target machine)
```
py -m pip install -r requirements.txt -r requirements-build.txt
build.bat
```
Produces `dist\SkynamoGeo.exe` (single, double-clickable, no console window).
> One-file exes can trip antivirus/SmartScreen heuristics on first run — you may
> need to allow it.

---

## 4. Credentials & settings

- **OpenStreetMap (Nominatim)** — no key or account needed. The public service
  is rate-limited to ~1 request/second (the tool throttles itself).
- **Skynamo API key** — Skynamo Insights → Settings → Integration Tokens →
  *Add access token*.

**API keys and the instance name are never stored.** You re-enter both every
time you launch the app. The GUI's **"Remember settings"** checkbox only
persists **non-secret settings** (country, replace flag, selected address
fields, route planning limits) to `%APPDATA%\SkynamoGeo\config.json`. Things
that must stay separate per instance — each rep's remembered start point and
the visit-history cache — are filed under a one-way fingerprint of the
instance name, never the name itself. On startup the app removes any instance
name an earlier version saved, and purges any API keys an earlier version
saved to the Windows Credential Manager.

---

## 5. Skynamo API reference (as used here)

- **Base URL:** `https://api.skynamo.me/v1`
- **Auth headers:** `X-API-CLIENT: <instance name>`, `X-API-KEY: <api key>`,
  `Content-Type: application/json`
- **List customers:** `GET /customers?page_number=N&page_size=200`
  (max page size 200). Response: `{ "data": [...], "page": { "total_item_count": N, ... } }`.
  Each customer has a top-level boolean `active` (default `true`).
  `SkynamoClient.fetch_all_customers(active_only=True)` filters out inactive
  customers by default (pagination still counts raw rows, so termination is
  unaffected). Pass `active_only=False` to include them.
- **Update location:** `PATCH /customers` with an **array** of objects:
  ```json
  [{ "id": 123, "location": {
       "latitude": -33.92, "longitude": 18.42,
       "accuracy": 10, "is_approximate": false } }]
  ```
  > Note: `/customers/{id}` is **GET-only**. Updates must go to the collection
  > endpoint `PATCH /customers`. (A wrong route returns AWS API Gateway's
  > misleading `{"message":"Missing Authentication Token"}` — that means *route
  > not found*, not an auth problem.)
- Address data lives in each customer's `custom_fields` array
  (`[{id, name, value}]`), never as top-level fields. Field names vary per
  instance, which is why mapping is interactive.
- **List products:** `GET /products?page_number=N&page_size=200` (same envelope
  and paging as customers). Each product has `id`, `code` (unique), `name`,
  `active`, and `files` (an array of file GUIDs).
- **Upload a file:** `POST /files` with `{ "filename": "...", "content": "<base64>" }`.
  The response's `data[].id` is the created file's **GUID**.
- **Attach a file to a product:** `PATCH /products` (collection endpoint, array
  body) with `[{ "id": 42, "files": ["<guid>", …] }]` — matched by **`id`**
  (`ProductPatch` declares it required; `code` is only a fallback when the
  product has no id).
  Send the full desired `files` list; this same call is used to attach (merge),
  replace, and detach — it just sets the product's `files` to exactly what you send.
- **Read a file:** `GET /files/{guid}` returns the file's metadata (incl.
  `filename`) — used to show attached images by name.
- **No delete endpoint exists.** There is no `DELETE /files/{guid}` and no
  `DELETE /products/{id}`. Removing an image from a product means PATCHing the
  product's `files` list without that GUID (detach); the file object itself is
  not deletable via the public API.

The full spec is saved in `skynamo_swagger.json` for reference.

### Further reading — the knowledge articles in `docs/`

The notes above cover only the slice of the API this toolkit uses. Three standalone articles document
the wider picture:

- **[Skynamo Public API — Complete Reference](docs/skynamo-public-api-guide.md)** — all 62 paths and
  118 operations of `v1.0.28`: connecting, pagination, the filter syntax, write semantics, files,
  custom fields, an explicit can/cannot list, troubleshooting, and a full field reference for every
  schema.
- **[Pulling Skynamo data for BI with the Public API](docs/skynamo-public-api-for-bi.md)** — the
  extraction-capability matrix, three delta tiers, the `row_version` watermark pattern, Python and
  Power Query extractors, and a dimensional model.
- **[Skynamo Reporting API and the Power BI Connector](docs/skynamo-reporting-api-and-powerbi.md)** —
  the *separate, paid* Analytics API (`v2.0`): OAuth2 client-credentials, its filter query language,
  reporting periods, bookmark-based deltas, published rate limits, and the official Power BI
  connector.

> `skynamo_swagger.json` is `v1.0.27`; the articles are written against the live `v1.0.28`
> (`https://apidocs.skynamo.com/swagger_2.0.1023_1.0.28.json`). The only differences are
> `DELETE /visitfrequencies` and the `ignore_deals` flag on `/dealgroups`.

---

## 6. Geocoding & accuracy logic

### Role-based field mapping (accuracy starts here)
Each chosen Skynamo field is tagged with the address component it holds —
**street / city / state / postcode / country**, or **other** (folded into the
street line). From that mapping `customers.build_query` produces an
`AddressQuery` with two forms:
- `text` — a clean, canonically-ordered single-line address (street, other,
  city, state, postcode, country) used as a fallback query and for
  display/reports;
- `structured` — a `{street, city, state, postalcode, country}` dict used for
  Nominatim's **structured search**.

Values are cleaned first (`clean_value`): whitespace collapsed and junk
placeholders — `""`, `"0"`, `"-"`, `"N/A"`, `"none"`, `"null"`, `"."` — dropped
so they never skew a match.

### OpenStreetMap (Nominatim) accuracy
- Uses the `structured` components rather than one free-form string — far more
  precise — and **falls back** to the free-form `text` only if that finds
  nothing.
- Fetches several candidates (`limit=5`, `addressdetails=1`, `dedupe=1`) and
  keeps the **most precise** one (`_pick_best`: building > road > area, ties
  broken by Nominatim's `importance`) instead of blindly taking the first.

### Precision → accuracy
Nominatim reports how precise each match is, which we translate into the
Skynamo `accuracy` value (metres) so downstream reports can trust precise pins
and treat coarse ones as approximate:

| OSM precision (bucketed `addresstype`) | Meaning                | accuracy (m) | Confidence |
|----------------------------------------|------------------------|--------------|------------|
| `OSM_BUILDING`                          | building/house/amenity | 25           | high       |
| `OSM_ROAD`                              | street-level match     | 200          | **low**    |
| `OSM_AREA`                              | suburb/town centroid   | 3000         | **low**    |

- Any of the **low** precisions above is treated as **low confidence**: written
  with `is_approximate=true`, a coarse accuracy, and surfaced in the
  report/table for manual review.
- **Result validation** (`engine._validate_result`): the matched country and
  postcode are compared against the input. A country mismatch (vs the 2-letter
  code) or a postcode mismatch (vs a mapped postcode field) also flags the row
  low-confidence with a note — catching pins that landed in the wrong place even
  when the provider reported a "precise" match.
- An optional **2-letter country code** (e.g. `ZA`) restricts geocoding to that
  country (`countrycodes=xx`), which removes wrong-continent matches for bare
  street names.
- See `ACCURACY_BY_PRECISION` and `LOW_CONFIDENCE_PRECISIONS` in
  `skynamo_geo/config.py`. (Standing rule: always send an `accuracy` value;
  derive it from precision when available, otherwise default ≥1000.)

---

## 6a. Product image import

Point the **Product Images** tab at a folder of images. Each image is matched to
a Skynamo product by the **product code** in its filename, then uploaded and
attached to that product.

### Naming rules
- Name each file after the product code: `ABC.png` → product `ABC`.
- **Multiple images per product** use a trailing sequence, separated by `_` or a
  space, using digits *or* a letter for order:
  `ABC_1`, `ABC_2` / `ABC 1`, `ABC 2` / `ABC_A`, `ABC A`.
- If a product code contains a character that can't appear in a filename
  (`/ \ : * ? " < > |`), write it as a **hyphen** (`-`): code `AB/C` → file `AB-C.png`.
- Only **PNG** and **JPG/JPEG** are supported (checked by extension *and* by the
  file's actual content, so a mis-named file is caught).

### How matching works
Filenames are ambiguous (is `-` a real hyphen or an escaped `/`? is `ABC_1` the
code `ABC` plus sequence 1, or a literal code `ABC_1`?), so the tool doesn't try
to reverse a filename into a code. Instead it applies the **same** hyphen-escaping
to every real product code and matches the filename against that set — trying the
whole filename as a literal code first, then the code with a trailing sequence
marker removed. If two different codes escape to the same filename form, the match
is flagged **ambiguous** and skipped rather than guessed.

### Upload
Skynamo has no dedicated product-image endpoint, so upload is two steps:
`POST /files` (the image, base64-encoded, **plus a `content_hash`** — the API
rejects an upload without one, `F002: Content hash is required.`, even though
the spec lists no required fields) returns a file **GUID**, then
`PATCH /products` attaches it via `{ "id": 42, "files": [guid, …] }`. The
product is identified by **id** — a patch keyed only on `code` is rejected, and
shows up as every image uploading and then failing to attach.
Images for one product upload in sequence order. The preview table shows an
**Existing** column (how many images the matched product already has).

**Speed.** Four products upload at the same time (each product's own images
still go up in order). If Skynamo answers "too many requests" the tool waits as
long as it is asked to and tries again, rather than failing the image. Cancel
lets the images already on their way finish (and attaches them), then stops.

**Large photos are shrunk first (on by default).** Any photo over **1.5 MB** is
re-encoded smaller before it is sent: it stays the same format, its longest side
comes down to 2048 px (smaller still if needed to get under 1.5 MB, but never
below 800 px), and it is never made bigger. A photo taken sideways is turned
the right way up, and the camera metadata, including any GPS position, is not
sent. **Only what is sent changes — the file in your folder is untouched.**
Each shrunk image's report note says by how much, and the log totals it. Untick
**"Shrink photos over 1.5 MB before uploading"** to send every file as it is.

**Merge (default):** the tool sends the **union** of the product's existing
files plus the new ones, so images already on the product are preserved.

**Replace (tick "Replace existing images"):** the product's files list is set to
*only* this run's uploaded images — anything it had before is dropped (detached).
The report notes how many existing images were replaced.

> **Uploaded files expire in about 15 minutes if nothing attaches them.** The
> upshot is that a failed run leaves nothing behind to clean up — unattached
> files disappear on their own, so retrying costs you nothing and there are no
> orphans accumulating on the instance.

### Filing the images away afterwards (optional)
Tick **"After uploading, move processed files into 'Successful' and 'Failed'
subfolders"** (CLI: it asks) and the run finishes by moving each image out of
the folder it came from and into a subfolder of it:

| Outcome | Goes to |
|---|---|
| `uploaded` | `Successful/` |
| `upload-failed` | `Failed/` |
| `no-matching-product` | `Failed/` |
| `ambiguous-match` | `Failed/` |
| `unsupported-format` | `Failed/` |
| `pending-upload` (matched but you unticked it) | **stays put** |

So what is left loose in the folder is exactly what the run did not deal with.
Points worth knowing:

- **Off by default** — it rearranges your own files. The setting is remembered
  between sessions once you tick it.
- **Nothing is ever overwritten.** A name already used by an earlier run gets a
  suffix: a second `ABC.png` is filed as `ABC (2).png`.
- **A cancelled run files nothing** and leaves the folder exactly as it was.
- **Re-running is safe.** The scan only looks at files sitting directly in the
  folder, so `Successful/` and `Failed/` are never picked back up.
- A file that cannot be moved (locked, permissions, vanished) is left where it
  is and the reason is logged and written to the report — the upload itself is
  never rolled back or lost over it.
- The report's `moved_to` column records where each file went.

### Manage / remove existing images
The **Manage Images** tab views and removes images already on a product. Enter a
product code and **Load Images**; the tool resolves each attached file's GUID to
its filename (`GET /files/{guid}`) and lists them. Tick the ones to remove and
**Remove Selected from Product**.

> **"Remove" means detach, not delete.** Skynamo's public API has *no* delete
> endpoint (no `DELETE /files/{guid}`, no `DELETE /products/{id}`). Removal
> re-`PATCH`es the product's `files` list without the ticked GUIDs, so the image
> no longer shows against the product — but the underlying file may still exist
> on Skynamo's servers.

### When images fail
The on-screen table's **Status** column says *what* happened; the **log** below
it says *why*, grouped by cause, and the **status line** above the log carries
the commonest cause (it never scrolls away). A run of a thousand images that
all fail for one reason therefore reads as one line, not a thousand. **Save
Report CSV** has the per-image detail, including the specific product code or
API response for each row.

If images fail and the reason is not enough to act on, run:

```
py diag_image_upload.py
```

It works in three phases and stops before anything you have not agreed to:
sizing every image in the folder offline (base64 inflates a request by ~33%, and
a gateway cap of ~6MB per request means an image over roughly 4.4MB cannot be
uploaded at all — this alone can explain a whole run failing); then a read-only
check that your filenames match products and that those products carry the `id`
the patch needs; then, only if you say yes, one 1x1-pixel test upload and an
attach tried several ways, printing every status and body in full. The API key
is redacted, so the output is safe to share.

### Log & report
Every outcome shows in the on-screen table and log, and **Save Report CSV**
writes a report — for uploads: `filename, product_code, matched_product,
sequence, status, moved_to, notes` (statuses `pending-upload`, `uploaded`,
`no-matching-product`, `unsupported-format`, `ambiguous-match`, `upload-failed`);
for removals: `product_code, matched_product, filename, file_guid, status, notes`
(statuses `attached`, `fetch-failed`, `removed`, `remove-failed`).

---

## 6b. Route planning

The **Route Planning** page works out which customers each rep is due to visit,
splits them into day routes for a week, and puts each day in a sensible order.

**Who is due** comes from Skynamo's visit frequencies ("once every 2 weeks")
and each customer's visit history. "Twice a week" means *fewer than two visits
in the last seven days*, not "every 3.5 days", and months are calendar months.
Customers not due this week are not listed.

**How to use it**

1. **Setup**: connect (instance + API key, never saved). The first time, this
   reads the whole visit history — the API offers no way to ask for less — and
   shows how many requests that is before it starts. Later runs the same day
   reuse a local cache.
2. Set the week, working days, holidays and limits: hours per day, stops per
   day, minutes on site, average speed and a road-winding factor.
3. Give each rep a **start address** (their home or office) — or type `lat,lng`
   to be exact. It is used as the start and end of every day, remembered on this
   PC, and only ever sent to OpenStreetMap to look it up.
4. **Plan routes** switches to **Results**: every visit with its day, order,
   arrival and departure time — and every customer that couldn't be planned,
   with the reason.
5. **Save map & itinerary** writes one HTML page per plan — a route map for each
   rep and day, a printable timetable, and Google Maps / Waze links. **Save CSV**
   writes the same as a spreadsheet.

**Why a customer might not be planned**

| Status | Meaning |
|---|---|
| `over-capacity` | Due, but the week is full; the least overdue are left out first |
| `out-of-range` | Over 300 km from the rep's start, or too far for a day trip — usually a bad pin |
| `no-location` | No coordinates — fix it in Customer Geolocation |
| `already-scheduled` | An open scheduled visit already covers it this week |
| `customer-not-found` | Inactive, deleted, or not visible to this API key |
| `invalid-frequency` | The visit-frequency record can't be planned from (e.g. 0 visits) |

**Good to know**

- Distances are **straight-line** estimates scaled for roads: free, offline,
  and good for putting stops in the right order. They are not live traffic.
- A pin marked approximate is planned but flagged, and its navigation links use
  the customer's address instead of the pin.
- Google Maps links hold up to nine stops each, so a long day becomes two or
  three links that follow on from each other. They start from wherever the
  phone is and hold only customers: a rep's start point is often their home,
  and a link is the part of the page most likely to be forwarded. Waze takes
  one stop per link.
- Cancelling a plan part-way shows nothing: a week planned for only some of the
  reps is not a plan.
- **Writing the plan into Skynamo as scheduled visits is not built yet.** It
  waits on `py diag_route_planning.py`, which measures how the API treats
  scheduled-visit times and batches on a live instance first.

---

## 7. The engine (skynamo_geo/engine.py)

Three steps, so any UI can do **check-then-preview-then-commit**:

- `verify_customers(customers, field_roles, replace_existing, on_progress,
  should_cancel) -> Verification` — **no network at all.** Builds each address
  from `field_roles` (an ordered list of `(field_name, role)`) and sorts every
  customer into `to_geocode` or `omitted` (Plans with a reason: already has
  coordinates, no address, or only a country/province). `summary()` gives the
  counts for the log.
- `geocode_customers(geocoder, verification, country, on_progress,
  should_cancel) -> list[Plan]` — geocodes the verified customers only,
  validates each result, and builds `Plan` objects. **Performs no writes.**
  Refuses a verification that was cancelled before it finished.
- `write_locations(client, plans, on_progress, should_cancel) -> report_rows`
  PATCHes only plans where `include` is true and the plan is `writable`
  (has coordinates). Updates each plan's status in place.
- `summarize(plans)` — counts by status. `write_report(rows, path)` — CSV.

Both accept:
- `on_progress(event)` — `event = {phase, index, total, name, status, message}`,
  emitted per item. The GUI pushes these onto a queue and updates widgets on the
  main thread; the CLI prints them.
- `should_cancel()` — returns `True` to stop cleanly (the GUI's Cancel button).

`replace_existing=False` (default) only fills in **missing/zero** coordinates;
`True` overwrites existing ones. Zero/`"0"`/null lat-or-lng all count as missing
(see `has_coordinates` in `customers.py`).

---

## 8. Report / CSV columns

`customer_id, code, name, status, address_used, latitude, longitude,
accuracy, match_precision, notes`

Statuses: `updated`, `updated-low-confidence`, `skipped-has-coordinates`,
`skipped-no-address`, `geocode-failed`, `update-failed` (and `pending-write`
during preview, before committing).

---

## 9. Testing

```
py test_engine.py        # geolocation engine: plan statuses, no-write-in-preview, accuracy
py test_geocoder.py      # OSM precision mapping + query building
py test_geocode_cache.py # lookup cache: cancel then resume, expiry, failure-safe
py test_products.py      # image filename parsing/escaping/matching/format sniff
py test_client.py        # Public API: exact PATCH/POST bodies, error and network paths
py test_image_engine.py  # image engine: match/upload, replace mode, list/remove attached images
py test_image_shrink.py  # shrinking photos over 1.5 MB before upload
py test_cli_images.py    # CLI image flows: confirmation gating, deselection, replace warning
py test_reporting_client.py  # OAuth token cache/refresh, 401 retry, 429 backoff, throttle, filters
py test_report_store.py      # schema from registry, idempotent upsert, period-scoped bookmarks
py test_report_engine.py     # plan makes no calls; bookmark advances only after a commit
py test_dashboard.py         # renders from a seeded store; self-contained; escapes instance text
py test_diag_redaction.py    # the auth diagnostic never prints a token, secret or row value
py test_visit_due.py     # who is due when: windows, calendar months, time zones
py test_routing.py       # haversine, 2-opt, the day split checked against brute force
py test_route_engine.py  # load + plan a synthetic week; cancel, repeat visits, cache keys
py test_route_map.py     # navigation links + the route map page; no start point leaks
py test_settings.py      # the instance name is never kept on disk; old copies scrubbed
py test_gui_smoke.py     # GUI (all six pages) builds and tears down cleanly
```

If a Reporting API connection fails, `py diag_reporting_auth.py` shows the token
exchange and endpoint probes in detail. Its output is redacted (tokens,
credentials, identifying JWT claims and row values) so it can be shared.
Every suite is offline: fake clients/sessions, in-memory SQLite, and byte
fixtures in temp folders — no network and no real credentials. They assert the
things that matter structurally: preview/plan phases write nothing and make no
API calls, only approved rows are committed, bookmarks never advance before their
rows commit, and the dashboard never references an external resource.

**Not yet automated:** a true end-to-end run against a live Skynamo instance. Use
each tab's preview/plan step to eyeball results before committing, and see
[§12.2](#122-credentials) for the Reporting API credentials needed to try that
side at all.

---

## 10. Extending it (where to plug in)

- **Another geocoder** (e.g. Mapbox): subclass `Geocoder` in `geocoder.py` and
  construct it in the GUI/CLI connect flow in place of `NominatimGeocoder()` —
  no engine changes needed.
- **Map preview** of pins before committing: a widget (e.g. `tkintermapview`) or
  Qt/web view consuming the existing `Plan` list.
- **Batch PATCH**: the Skynamo endpoint already accepts an array; optimise inside
  `write_locations` only.
- **Headless/scheduled runs**: call `engine.verify_customers` +
  `engine.geocode_customers` +
  `engine.write_locations` (or `image_engine.scan_images` +
  `image_engine.upload_images`) directly — the core has no UI dependency.
- **Reporting/Dashboards in the CLI**: `report_engine` and `dashboard` are
  UI-agnostic like everything else, so a `report`/`dash` feature could be added
  to `skynamo_geolocation.py` alongside the existing three with no core changes.
- **More reporting entities**: add an entry to `REPORTING_ENTITIES` in
  `skynamo_geo/reporting_config.py` — the client, store schema and extract engine
  all drive off that registry, so no other code changes.

---

## 12. Reporting

The **Reporting** tab extracts business data into a local database, which the
Dashboards tab then reads. It uses Skynamo's **Reporting API** — a different
product from the Public API the rest of this tool uses.

### 12.1 How it differs from the Public API

| | Public API | Reporting API |
|---|---|---|
| Host | `api.skynamo.me/v1` | `analytics-api.svc.skynamo.me` |
| Auth | `X-API-KEY` + `X-API-CLIENT` | **OAuth2 client credentials → JWT** |
| Cost | included | **paid add-on** |
| Direction | read **and write** | **read only** |
| Dates | build it yourself | 21 named reporting periods, financial-year aware |
| Deltas | `row_version` on some paths | **bookmarks** (`x-bookmark` header) |
| Rate limits | undocumented | **published and tight** (see below) |

Full reference: [docs/skynamo-reporting-api-and-powerbi.md](docs/skynamo-reporting-api-and-powerbi.md).

### 12.2 Credentials

**Skynamo insights → Settings → Integration Tokens → *Add client credential***.

> This is the same screen as the Public API key, with a **different button**.
> *Add access token* gives you an `x-api-key` (Public API); *Add client credential*
> gives you a **Client ID + Client Secret** pair (Reporting API). Clicking the wrong
> one is the most common setup mistake. If the button is missing, the paid add-on
> probably isn't enabled on your subscription.

As with the Skynamo API key, **neither the Client ID nor the Secret is ever
stored** — you re-enter them each session. Only your period and entity selection
persist.

### 12.3 Reporting periods and rate limits

You pick a named period rather than building date filters. The rate limit **scales
inversely with how much data the period covers**, so choose the shortest period
that answers your question:

| Limit | Periods |
|---|---|
| 30 queries / 30s | `ThisDay`, `PrevDay`, `ThisWeek`, `PrevWeek`, `This30Days`, `Prev30Days`, `ThisMonth`, `PrevMonth` |
| 4 queries / minute | `This90Days`, `Prev90Days`, `FinThisQuarter`, `FinPrevQuarter` |
| 4 queries / 10 min | `This180Days`, `Prev180Days`, `This365Days`, `Prev365Days`, `FinThisYear`, `FinPrevYear` |
| **2 queries / 10 min** | `AllData` |

The tab shows the allowance for your current selection and warns when a run will be
throttled. It self-throttles rather than failing, so a large run just takes longer.
**`AllData` is for a one-off backfill, not a schedule** — seed history once, then
use a short period with bookmarks.

### 12.4 How an extract works

1. **Plan Extract** — reads the stored bookmarks and shows, per entity, whether it
   will be a **full** load or a **delta**, and what it will cost. **Makes no API
   calls at all.**
2. Untick anything you don't want (same tick-the-row behaviour as the other tabs).
3. **Run Extract** — fetches each entity (sub-entities expanded in the *same* call,
   which is far cheaper than paging), merges the rows into the store by primary key,
   records the run, and only *then* advances the bookmark. A failure on one entity
   never aborts the rest.
4. **Save Report CSV** for a per-entity record of what happened.

Entities in this version: `activities` (with **all 11** sub-entities — see
below), `customers` (with invoices, targets), `users` (with targets),
`products`, `invoices`.

### 12.5 What kind of activity was it?

"Activity" on its own is vague, so the extract pulls every sub-entity the
endpoint offers and stores each as its own table. Two things then tell you what
actually happened:

- **`activities.activity_type`** — the activity's own type (Visit, Order, Quote,
  Call, Credit Request, Form, …). The values come from your instance, so the
  dashboard groups by whatever it finds rather than a fixed list.
- **What it produced** — each document type lands in its own table:

| Document | Header table | Line-item table |
|---|---|---|
| Orders | `order_totals` | `order_items` |
| Quotes | `quote_totals` | `quote_items` |
| Credit requests | `credit_request_totals` | `credit_request_items` |
| Visits | `activity_visits` | — |
| Surveys / stocktakes | `surveys` | — |
| Completed forms | `activity_forms` | — |
| Comments | `activity_comments` | — |
| Emails | `activity_emails` | — |

All of it arrives in the **same** API request, so pulling the full breakdown
costs **no extra calls** and nothing against the rate limit — only a larger
response.

Two notes on the data. `order_totals.quote_id` records the quote an order came
from, which is what makes quote→order conversion measurable (the dashboard shows
it). And comments and emails have no unique id in the API, so the store derives
a deterministic key from their contents — multiple comments per activity are
kept, and re-extracting the same ones doesn't duplicate them.

The store lives at `%APPDATA%\SkynamoGeo\reporting.db` (plain SQLite — open it with
any SQLite tool if you want to query it directly). Re-extracting the same rows is
idempotent, so running twice never duplicates data.

> **Two caveats worth knowing.** Bookmarks report *added* data, not deletions, so
> rows deleted in Skynamo linger until a reconcile marks them deleted. And the API
> spec has known defects — two endpoints declare the wrong response schema and 7 of
> 11 are undocumented — so the column definitions in `reporting_config.py` should be
> confirmed against your instance before you rely on them.

---

## 13. Dashboards

The **Dashboards** tab renders the local store into **one self-contained `.html`
file**: charts are inline SVG, the CSS is inline, and nothing loads from the
internet. It opens in any browser, prints cleanly, and can be emailed as-is.

Because it reads only the local store, **building a dashboard makes no API calls**
— it's free to rebuild as often as you like, and costs nothing against your rate
limit.

Panels:

- **Overview** — orders and value, invoiced, outstanding, visits, active customers
- **What the activities were** — count by `activity_type`
- **Documents produced** — orders / quotes / credit requests / visits / surveys /
  forms / comments / emails, counted per document rather than per line
- **Value by document type** — quotes beside orders, with **quote→order
  conversion** where the order records the quote it came from
- **Survey / stocktake findings** — average recorded stock level per product
- Order value over time, top customers, top products, visits by user, visit type
  (on-site/off-site/scheduled), targets vs actuals
- **Data freshness** — when each entity was last extracted and the exact server
  window (`x-date-range`) it used, so nobody mistakes a stale dashboard for a
  live one

Any panel with no data says so explicitly rather than rendering an empty box. If
the whole store is empty, the tab tells you to run an extract first.

---

## 14. Change log

- **v2.17.0** (2026-12-08) — **Running out of API calls no longer fails an
  image import.** A Skynamo API key allows a set number of calls a day (5,000 on
  Standard, 25,000 on Pro). When the key runs out part-way through an upload,
  the upload now pauses and asks for another API key for the same instance;
  once it is accepted the upload carries on from where it stopped, and images
  already sent are attached. A key that does not work is refused and you are
  asked again — the old one stays in use meanwhile. If you stop instead, no
  image is marked as failed: everything not finished stays in the folder (not
  moved to `Failed/`) and the log says how many, ready to upload again with
  another key or the next day. Connecting with a key that has run out now says
  so, rather than "check your API key". The extra key is never saved, like the
  first. The command line asks the same question.
- **v2.16.1** (2026-12-08) — **Smoother window.** Clicking a section in the left
  menu now opens it straight away (about 0.05 s, was up to 0.6 s, long enough
  that a click looked ignored): the menu no longer changes width when a
  different section is selected, and pages are swapped instead of re-laid out.
  Moving the window between screens with different scaling (e.g. a 125% laptop
  and a 100% monitor) redraws each part of the window once instead of three
  times, is roughly twice as fast, and no longer leaves some panels drawn at the
  old size afterwards. A text box on a section you have left no longer keeps the
  keyboard.
- **v2.16.0** (2026-12-03) — **Faster product-image uploads.** Four products
  now upload at the same time instead of one image after another, and a photo
  over 1.5 MB is shrunk before it is sent (on by default; untick "Shrink photos
  over 1.5 MB before uploading" to turn it off). The shrunk copy keeps its
  format, is at most 2048 px on its longest side, is turned the right way up,
  and carries no camera metadata (so no GPS position); the file in the folder is
  never changed. If Skynamo says "too many requests", the upload or attach now
  waits and retries instead of failing. Cancel finishes the images already on
  their way and attaches them, so nothing uploaded is left to expire. Pillow is
  now a listed requirement.
- **v2.15.0** (2026-11-26) — **A cancelled geocoding run is no longer lost.**
  Every OpenStreetMap answer is saved on this PC
  (`%APPDATA%\SkynamoGeo\geocode_cache.db`) the moment it arrives. Preview
  again after cancelling, closing the app or a crash, and the customers already
  looked up are answered instantly; only the rest are looked up, at the usual
  one a second. The log says how many came from the saved answers. The saved
  answers hold OpenStreetMap's match, not the customer's own address. If
  OpenStreetMap does not answer a lookup it is no longer reported as "could not
  be geocoded": the customer is marked failed with a note to Preview again, the
  run carries on, and nothing wrong is saved. Saved answers expire (180 days,
  or 30 for "not found") so changes on OpenStreetMap are picked up.
- **v2.14.0** (2026-11-26) — **Customer Geolocation checks every customer
  before geocoding.** Preview now runs a check first, with no network: customers
  with no usable address (including those with only a country or province) are
  left out, and so are customers that already have coordinates unless *Replace
  existing* is ticked. The log shows the counts, the preview table shows only
  the customers that were looked up, and the report CSV lists every left-out
  customer with its reason. OpenStreetMap is no longer contacted at Connect, only
  once the check has finished and only if there is something to look up.
  Also includes these fixes to v2.13.1: the app can no longer fail
  to start, or Connect silently do nothing, when `config.json` is read-only or
  locked (for example by OneDrive sync); a failed settings write is simply
  retried next time. Connecting on Route Planning no longer rewrites
  `config.json` (a damaged one could have been replaced, losing your other
  settings). An old API key stored under the instance name is now removed even
  if the Windows Credential Manager is briefly unavailable on the first start
  after the upgrade. Cancel now works from the very first step of Connect, and
  when the instance's time zone cannot be read the log says why (for example
  "try again later"). Remembered rep start addresses are always saved under the
  same key they were read from.
- **v2.13.1** (2026-10-26) — **Route planning fixes, and the instance name is
  no longer saved.** The instance name is now typed each session like the API
  key; per-instance data is filed under a fingerprint, and a name saved by an
  earlier version is removed on startup (remembered rep start points are kept).
  Route planning: a cancelled plan is no longer shown as if complete; a
  customer's second visit in a week is no longer booked when the first could
  not be; every date (visit history, open visits, the day's clock) is read in
  the instance's time zone, so an evening visit near midnight lands on the
  right day; the history cache is rebuilt when visit frequencies or the time
  zone change; Google Maps links no longer carry a rep's start point; a failed
  Save map / Save CSV is reported instead of silently doing nothing; a long
  "slow down" from the server is reported rather than waited out, and Cancel
  works during a wait. The live probe now only calls a deleted test visit
  "gone" when the server says so.
- **v2.13.0** (2026-10-06) — **Route planning (read-only).** A new **Route
  Planning** page plans a week of visits for several reps at once: who is due
  (from visit frequencies and visit history), which day, in what order, and at
  what time — with a printable map and itinerary, a CSV, and Google Maps / Waze
  links. Nothing is written to Skynamo yet.
  - Due dates follow how a frequency actually reads: "twice a week" is fewer
    than two visits in the last seven days, not an interval; months are
    calendar months.
  - Each rep gets one tour that is then cut into days by an exact split, so a
    rep starting from home off to one side still gets compact days rather than
    long out-and-back wedges. Repeat visits to one customer are spaced apart.
  - Every due customer is either planned or listed with the reason it isn't.
  - New `diag_route_planning.py` measures what the API leaves undocumented —
    the time-zone format, how scheduled-visit times are read, whether batch
    writes are all-or-nothing, how big the visit history is — before any
    scheduled visit is written.
  - New `(value, error)` client reads with backoff on 429/503, since the visit
    history can only be read by walking every page.

- **v2.12.0** (2026-09-14) — **Reporting registry corrected against a live
  instance.** It had been written from a spec that declares the wrong response
  schema for two endpoints and leaves seven undocumented, so its columns were
  educated guesses until now.
  - **The keys are fine.** All six sub-entity primary keys that were guesses
    are present in the payload — that was the failure that silently discards
    every row of a table, and it is not happening. Four sub-entities had no
    rows in the sample and remain unverified.
  - **`/v2/invoices` could never be extracted.** It declares no sortable
    field, we sent a `limit` anyway, and the server answered HTTP 424 with a
    SQL syntax error — `OFFSET`/`FETCH NEXT` needs an `ORDER BY`. Paging is
    now omitted when there is nothing to sort by.
  - **A dozen declared columns are never sent** (and were always null):
    `comment` on activities, `latitude`/`longitude` on customers,
    `last_sync_time` on users, `description` on products, `product_code` and
    `product_name` on surveys, and six on document totals.
  - **Fields we were discarding are now captured** — every document and
    sub-entity row repeats its `customer_id`, `user_id` and `date`, so they
    can be joined without going back through activities.
  - **Quote→order conversion is withheld, not guessed.** An order does not
    carry the quote it came from, so the dashboard says the figure is
    unavailable instead of showing `0%`.

- **v2.11.1** (2026-09-14) — **Fixes to the redesign**, found by reviewing it.
  - **Disabled buttons were unreadable.** Nothing set `text_color_disabled`,
    and CustomTkinter keeps a button's fill when it is disabled, so the default
    grey label sat on a saturated green/blue fill at about 1:1 contrast.
  - **Manage Images had no primary button.** Its Remove action is red *and* the
    point of the screen, but the styling inferred "red means Cancel" and
    outlined it, making the destructive action look like a Cancel.
  - **Long helper text was clipped**, not wrapped — wraplengths were tuned for
    a window without the 206px rail. They now follow the window width (and
    account for display scaling), so they are right at any size.
  - `hover_color` was silently ignored on outlined buttons; it is honoured for
    secondaries, and the Cancel buttons no longer pass one that cannot be used.
  - Stale wording: four on-screen messages still sent you to a "tab".

- **v2.11.0** (2026-09-14) — **Redesigned interface.** Left navigation rail in
  place of the tab strip, a slate palette, and a clearer hierarchy throughout.
  - **The log is collapsed by default** behind a `▸ Log` toggle that shows a
    line count while shut — about 140px back on every tab, which took the
    Product Images table from 6 visible rows to around 11. It **opens itself**
    when anything fails, so failure reasons stay in front of you.
  - **One filled button per screen.** Preview/Plan are outlined (they are the
    first step, not the point of the screen), Cancel is outlined with red text
    so a disabled button is no longer the loudest thing on display.
  - Numbered step circles replaced with quiet section labels — they implied a
    wizard the app does not enforce.
  - Reporting's entity checkboxes wrap instead of running off the card and
    clipping the last one.
  - Taller table rows and a quieter table header.

- **v2.10.5** (2026-09-01) — **Fix: link uploaded images to their product with
  a `transaction_id`.** Images uploaded fine and then could not be attached
  (`P023: File guid ... not found`), and the file could not be read back by its
  own GUID either — which looked like the upload storing nothing. It wasn't:
  an uploaded file is linked to whatever references it by a **transaction id**,
  sent on the upload *and* on the patch that attaches it. Until that link is
  made the GUID simply does not resolve. `ProductPatch.transaction_id` is
  documented as "The transaction id associated with files in order to link
  files to a product", and the same field is on `CustomerPatch`, `OrderPost`,
  `QuotePost` and `CreditRequestPost` — it is the standard mechanism, and we
  had never sent it. One transaction is minted per product, since a patch links
  "the files of this transaction" and sharing one across products could attach
  the wrong images.
  - The engine and CLI fakes now enforce the linkage rather than accepting
    anything, answering with the real `P023` body when a patch omits the
    transaction its files came in under.

- **v2.10.4** (2026-09-01) — **Uploads work; the attach now explains itself.**
  With `content_hash` sent, images reach Skynamo and `PATCH /products` answers
  `P023: File guid '...' not found` — the API issuing a GUID and then refusing
  it. That has two opposite causes (the file was never really stored, or the
  patch rejects a valid GUID), so a failed attach now spends one
  `GET /files/{guid}` per product to say which, in the reported reason.
  - **Grouping actually groups now.** A run of 51 failures reported "Commonest
    (3)" because the cause included the API's body, which quotes each
    offending GUID — so every product looked like a different problem. Coded
    messages are extracted and de-duplicated, and quoted values blanked, so one
    underlying problem is one line at any scale.
  - The read-back's own status is reported too (404 means never stored; 403 or
    500 mean something else entirely), and `diag_image_upload.py` now probes
    ten `content_hash` forms, reading each resulting file back with a raw GET
    so the full status and body are visible.

  > **Where this got to:** with this build a live run reports that the uploaded
  > file *cannot be read back*, i.e. `POST /files` accepts the request, returns
  > a GUID, and stores nothing — the signature of a `content_hash` that passes
  > the presence check but is wrong for the bytes. The algorithm is not in the
  > spec, so it needs either the diagnostic's probe or an answer from whoever
  > owns the API.

- **v2.10.3** (2026-09-01) — **Fix: every image upload rejected with "F002:
  Content hash is required."** `POST /files` needs a `content_hash` alongside
  `filename` and `content`. The API spec lists no required fields for a file
  upload and describes the field only as "(base64string)" without naming an
  algorithm, so we never sent it and every upload failed. It is now sent as
  base64 of the digest of the file's raw bytes, with the algorithm set in one
  place (`FILE_HASH_ALGORITHM`); `diag_image_upload.py` probes the plausible
  alternatives against a live endpoint if that turns out to be the wrong one.
  Content that cannot be base64-decoded is reported rather than raised, so one
  bad file cannot abort a whole run.

- **v2.10.2** (2026-09-01) — **You can now see why an image failed.**
  A 1003-image run failed on every image and the screen showed no reason at
  all: per-item outcomes went to a status label that the next image
  immediately overwrote, and the results table has no notes column, so the
  reason only ever reached the saved CSV. That was half of this feature's
  original requirement missing.
  - Reasons are logged **grouped by cause**, commonest first — a thousand
    images failing one way is one line with a count, not a thousand lines.
  - The **dominant cause goes to the status line**, which does not scroll, so
    it is readable without hunting through a four-line log box.
  - API error bodies in reports widened from 200 to 500 characters; 200 could
    cut off the part that says why.
  - New `diag_image_upload.py`: sizes the folder offline (a request-size limit
    can fail every upload on its own), checks matching and product ids
    read-only, then — only with your say-so — does one tiny test upload and
    tries the attach several ways, printing full responses with the API key
    redacted.

- **v2.10.1** (2026-09-01) — **Fix: product images uploaded but never attached.**
  Against a live instance every image reached Skynamo and then failed with
  *"uploaded but not attached"*. `PATCH /products` was identifying the product
  by `code`; `ProductPatch` declares **`id`** required, and the customer patch
  that already worked keys on `id`. It now does the same, falling back to `code`
  only for a product with no id, and sends file GUIDs as strings (`File.id` is
  declared an integer while `Product.files` holds strings). A network error
  during the attach is also returned like every other client error instead of
  aborting the whole run.
  - **Root cause of the class, not just the bug:** `SkynamoClient` — the only
    module that writes to the live API — had no tests at all. The engine tests
    use a fake client that accepts whatever it is handed and says OK, so a wrong
    request body passed every one of them. New `test_client.py` pins the actual
    URLs and JSON bodies against a fake session, and the engine/CLI fakes take
    `require_product_id=True` to reproduce the live rejection.

- **v2.10.0** (2026-09-01) — **File processed images into `Successful/` and
  `Failed/`.** After an upload run the images can be moved out of the folder
  they came from into two subfolders of it, so what stays loose in the folder is
  exactly what still needs attention. Uploaded images are filed as successful;
  anything the run could not upload — a failed upload, no matching product, an
  ambiguous code, an unsupported format — as failed. An image that matched but
  was left unticked is not touched. **Off by default** (it rearranges your own
  files) and remembered once ticked; the CLI asks before uploading. An earlier
  run's image is never overwritten (`ABC.png` → `ABC (2).png`), a cancelled run
  files nothing, a move that fails leaves the file where it is and says why, and
  the report gains a `moved_to` column. The scan is non-recursive, so a re-run
  never picks the two subfolders back up.
  - Also: the GUI smoke test no longer reads the real saved config. It asserted
    checkbox defaults that whatever you last ticked would override, so it passed
    or failed depending on the machine rather than the code.

- **v2.9.1** (2026-08-27) — **Review fixes to the breakdown.**
  - **Discarded rows are now reported.** If a sub-entity's primary key is not a
    field your instance returns, the store discards every row of it — and
    several of those keys are unverified guesses from a defective spec. A silent
    zero looked exactly like "there was no data"; the extract now emits a
    **WARNING** naming the table, the row count and what to do about it.
    `live_check_reporting.py` now diffs each **sub-entity**'s columns and key
    too (it previously only checked root entities), and suggests candidate
    `*_id` fields when the declared key is absent.
  - **Quote→order conversion could exceed 100%** — orders raised against quotes
    from an earlier window counted against only the quotes in this extract.
    Now scoped to quotes actually present, and labelled "in this extract".
  - **Survey panel could claim "no results" when there were some** — the row
    limit was applied before null stock levels were filtered out. Also grouped
    by product id rather than name, so distinct products sharing a name are no
    longer merged into one average.
  - **Negative values render correctly** — credit requests are refunds; bars are
    scaled by magnitude (an all-negative set previously drew outside the chart)
    and shown in amber.
  - **Read failures are named, not swallowed** — a locked database made a whole
    series vanish silently, reading as "there were none of those".
  - Activity types are capped like the other rankings; zero-count document types
    are omitted rather than drawn as empty bars; line counts moved out of the
    bar labels (they were being truncated mid-number and invited comparing two
    different metrics); "Value by document type" derives its tables from
    `DOCUMENT_TABLES` instead of re-hardcoding them.
  - **Synthetic keys treat absent and null identically** — the API is
    inconsistent, and hashing `"None"` duplicated the row on re-extract.
  - **One expanded call gets a longer timeout** and retries a network failure
    only once: each retry re-enters the rate-limit throttle, so on `AllData`
    (2 queries per 10 minutes) retries could burn the whole allowance.
- **v2.9.0** (2026-08-27) — **Activity breakdown.** "Activity" was too vague to
  act on, so the extract now pulls **all 11** of the sub-entities
  `/v2/activities` offers, not 3: quotes, credit requests, surveys, completed
  forms, comments and emails join orders and visits, each in its own table. This
  costs **no extra API calls** — sub-entities arrive in the same request.
  New dashboard panels answer "what was it": **activity count by type**,
  **documents produced** (per document, not per line), **value by document type**
  with **quote→order conversion**, and **survey/stocktake findings**. Comments and
  emails have no id in the API, so the store derives a deterministic key from
  their contents — multiple per activity are kept and re-extracting doesn't
  duplicate. The four sales-document shapes are now generated from one helper
  rather than four near-identical literals.
- **v2.8.1** (2026-08-27) — **Reporting fixes found in review.**
  - **Cross-thread SQLite crash.** The Reporting tab created the store on the
    connect worker and then used it from the main thread and other workers,
    which raised *"SQLite objects created in a thread can only be used in that
    same thread"* on Plan Extract. Writes now serialise on a re-entrant lock and
    **reads open their own connection**, so a label refresh can't freeze the UI
    behind a bulk upsert; WAL + `busy_timeout` cover separate connections.
  - **`upsert_entity` is now one transaction** — a failure part way through a
    sub-entity no longer leaves a root row (e.g. activities with no order lines).
  - **A token is no longer mistaken for access.** A wrong audience or a
    credential without the paid add-on still gets a token, then every data call
    401s; connecting reported "Connected" anyway. A `401`/`403` on the probe is
    now a real failure with an explanation, while other probe errors stay a
    caveat.
  - **Token errors now name the cause** (`invalid_client`, `access_denied`, an
    audience mismatch) instead of a generic "Authentication failed" — read from
    the standard OAuth fields only, never the raw body, which a gateway can echo
    the request (and therefore the secret) into.
  - **New `diag_reporting_auth.py`** — read-only auth diagnostic that shows the
    token exchange and probes, with bearer tokens, credentials, the JWT
    `sub`/`azp` and all row values **redacted** so the output can be shared.
    `test_diag_redaction.py` enforces that with canary values.
  - `test_gui_smoke.py` no longer depends on whether a real `%APPDATA%` store
    happens to exist (it passed on a clean machine and failed on a used one).
- **v2.8.0** (2026-08-27) — **Product images in the CLI.** The CLI now opens with
  a feature menu — `geo`, `images`, `manage` — or takes the feature as an
  argument (`py skynamo_geolocation.py images`) to skip it; `--help` prints usage.
  **images** matches a folder against product codes, prints a match summary
  (including *why* each unmatched/ambiguous/unsupported file was rejected) and how
  many images each product already has, then uploads only after you confirm, with
  optional individual selection. **manage** looks a product up by code, resolves
  its attached images to filenames and detaches the ones you tick. Replace mode
  spells out exactly which products will lose existing images and asks a second
  time. Both write the same CSV reports the GUI does. Credentials and connection
  are now a shared step, and the geolocation flow is unchanged. New offline suite
  `test_cli_images.py` drives the flows with scripted prompts, asserting nothing
  uploads before confirmation and that deselection is honoured.
- **v2.7.0** (2026-08-27) — **Reporting connector + Dashboards.** Two new tabs.
  **Reporting** talks to Skynamo's Reporting API (a separate paid product: OAuth2
  client credentials, read-only) and extracts activities/customers/users/products/
  invoices into a local SQLite store at `%APPDATA%\SkynamoGeo\reporting.db`, using
  bookmark deltas so repeat runs only fetch what changed. Plan-then-run: the plan
  phase makes **no API calls** and estimates the cost against the period's published
  rate limit (which the client also self-throttles to). **Dashboards** renders that
  store into one self-contained HTML file — inline SVG charts, no external requests,
  no new dependencies — with a data-freshness panel showing the server window each
  extract actually used. New core: `reporting_config.py` (the entity registry — the
  one place to add entities), `reporting_client.py`, `report_store.py`,
  `report_engine.py`, `dashboard.py`, plus `reports.py` which de-duplicates the CSV
  writer and `summarize` that were copied across the engines. Four new offline test
  suites. Also corrected a docs claim: files and products have no DELETE endpoint,
  but the Public API does have DELETEs for invoices/tasks/scheduled visits/order
  statuses/deal groups.
- **v2.5.0** (2026-07-23) — **Replace + manage product images.** The Product
  Images tab gains a **Replace existing images** option (upload sets the
  product's files to only this run's images instead of merging) and an
  **Existing** count column in the preview. New **Manage Images** tab: look up a
  product by code, list its attached images by filename (`GET /files/{guid}`),
  and remove (detach) selected ones. Skynamo has no delete endpoint, so removal
  re-PATCHes the product's `files` list without the removed GUIDs — the file may
  persist server-side. New: `client.get_file`; `image_engine` gains
  `replace_existing`, `AttachedImage`, `list_attached_images`,
  `delete_selected_images`; extended offline tests.
- **v2.4.0** (2026-07-23) — **Product image import.** New **Product Images** tab
  (the GUI is now a tab per feature): match a folder of images to products by the
  code in each filename and upload them. Naming supports multi-image sequences
  (`CODE_1`/`CODE 2`/`CODE_A`) and hyphen-escaped reserved characters; PNG/JPEG
  only (validated by content). Matching forward-transforms real product codes to
  their filename form and flags ambiguous collisions. Upload is `POST /files`
  (base64) → `PATCH /products` with the file GUID, preserving a product's existing
  files. On-screen log + CSV report of every outcome. New core: `products.py`,
  `image_engine.py`; new client methods `fetch_all_products`/`upload_file`/
  `attach_files`; new offline tests `test_products.py`/`test_image_engine.py`.
- **v2.3.0** (2026-07-23) — **Removed Google Maps.** Geocoding is now
  OpenStreetMap (Nominatim)-only — no per-lookup cost, no API key. Removed
  `GoogleGeocoder`, the provider picker (GUI segmented button, CLI prompt),
  the Google API key field, `GEOCODER_PROVIDERS`/`DEFAULT_PROVIDER`/
  `create_geocoder`, and the Google-derived location-type accuracy tiers
  (`ROOFTOP`/`RANGE_INTERPOLATED`/`GEOMETRIC_CENTER`/`APPROXIMATE`). The GUI
  and CLI now construct `NominatimGeocoder()` directly.
- **v2.2.0** (2026-07-09) — **Accuracy overhaul.** Address fields are now mapped
  to **roles** (street/city/state/postcode/country/other) in the GUI (a dropdown
  per field) and CLI. Nominatim uses those roles for a **structured search** with
  multi-candidate selection (`_pick_best`) and a free-form fallback — a big OSM
  precision gain; the same clean, role-ordered query also helps Google. Field
  values are cleaned (junk like "0"/"N/A" dropped). New **result validation**
  flags country/postcode mismatches as low-confidence. `geocode_customers` now
  takes `field_roles`; `config.py` gains role + cleaning constants; new offline
  tests in `test_geocoder.py`/`test_engine.py`.
- **v2.1.1** (2026-07-03) — **API keys are no longer remembered.** The GUI never
  stores the Skynamo or Google keys; the checkbox (now "Remember settings")
  persists only non-secret settings. Any keys saved by an earlier version are
  purged from the OS keyring on startup (`settings.purge_saved_credentials`).
- **v2.1.0** (2026-07-02) — Added **OpenStreetMap (Nominatim)** as a second
  geocoding provider, selectable in the GUI (segmented button; Google key field
  disabled when OSM is chosen) and CLI (select prompt). Free, no API key,
  self-throttled to 1 req/s per the Nominatim usage policy; OSM matches map to
  `OSM_BUILDING`/`OSM_ROAD`/`OSM_AREA` accuracy tiers. Provider choice persists
  in config. Restyled the GUI: dark theme on a `#1a1a1a` base, card panels,
  accent-coloured step badges, modern buttons/entries, dark results table.
  New offline `test_geocoder.py`.
- **v2.0.1** — `fetch_all_customers` now skips inactive customers by default
  (top-level `active` flag); `active_only=False` opts back in.
- **v2.0.0** — Refactored the single script into the `skynamo_geo` package;
  added the CustomTkinter GUI with preview-then-commit, background threading,
  cancel, secure credential storage (keyring), settings persistence, and a
  PyInstaller `.exe` build. CLI rewritten to share the engine.
- **v1.x** — Single-file CLI. Switched geocoding from Nominatim to Google Maps
  for accuracy; added precision-derived accuracy + low-confidence flagging;
  fixed the update route to `PATCH /customers` (array body); corrected
  pagination to `page_number`/`page_size`.
```
(When you add changes, append a dated entry here and update the relevant section above.)
```
