"""Offline smoke tests for the product-image engine: scan matches files to
products and performs no uploads; upload_images uploads only approved plans, in
sequence order, preserving each product's existing files; and, when asked,
files every processed image into a Successful/ or Failed/ subfolder. Uses a
fake client and a temp folder of image fixtures - no network."""

import itertools
import os
import shutil
import tempfile

from skynamo_geo import image_engine
from skynamo_geo.products import (
    collect_image_files, sequence_sort_key, unique_destination,
)
from skynamo_geo.config import (
    IMAGE_FOLDER_FAILED, IMAGE_FOLDER_SUCCESS,
    STATUS_IMG_PENDING, STATUS_IMG_UPLOADED, STATUS_IMG_NO_MATCH,
    STATUS_IMG_BAD_FORMAT, STATUS_IMG_AMBIGUOUS, STATUS_IMG_UPLOAD_FAILED,
    STATUS_ATT_LOADED, STATUS_ATT_FETCH_FAILED, STATUS_ATT_DELETED,
    STATUS_ATT_DELETE_FAILED,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16


class FakeClient:
    def __init__(self, upload_ok=True, attach_ok=True, files_by_guid=None,
                 require_product_id=False, require_transaction=False):
        self.uploaded = []   # (filename, content_b64)
        self.attached = []   # (code, [guids])
        self.attach_keys = []  # (code, product_id) per attach call
        self.attach_transactions = []
        self.upload_transactions = []
        self.guid_transaction = {}   # guid -> the transaction it came in under
        self.get_file_calls = []
        # A live instance will not attach a file that is not linked by its
        # transaction; set this to hold the engine to that.
        self.require_transaction = require_transaction
        self._n = itertools.count(1)
        self.upload_ok = upload_ok
        self.attach_ok = attach_ok
        # A live instance rejects a ProductPatch with no id (it is the declared
        # required field). Set this to hold the engine to that.
        self.require_product_id = require_product_id
        # guid -> filename; a guid absent from the map fails to resolve
        self.files_by_guid = files_by_guid or {}

    def upload_file(self, filename, content_b64, content_hash=None,
                    transaction_id=None, should_cancel=None):
        self.uploaded.append((filename, content_b64))
        self.upload_transactions.append(transaction_id)
        if not self.upload_ok:
            return None, "upload boom"
        # uploads run on several threads; next() on a count is atomic
        guid = f"guid-{next(self._n)}"
        # Remember which transaction each guid belongs to, the way the API does.
        self.guid_transaction[guid] = transaction_id
        return guid, ""

    def attach_files(self, code, files, product_id=None, transaction_id=None):
        self.attached.append((code, list(files)))
        self.attach_keys.append((code, product_id))
        self.attach_transactions.append(transaction_id)
        if not self.attach_ok:
            return False, "attach boom"
        if self.require_product_id and product_id is None:
            return False, "HTTP 400: id is required"
        if self.require_transaction:
            # An uploaded file is only linkable by the transaction it came in
            # under; otherwise its guid does not resolve. This is the live
            # failure, verbatim.
            unlinked = [g for g in files
                        if g in self.guid_transaction
                        and self.guid_transaction[g] != transaction_id]
            if unlinked:
                detail = ",".join(
                    f'"P023: File guid \'{g}\' not found."' for g in unlinked)
                return False, ('HTTP 400: {"message":"Some errors occurred",'
                               '"errors":[{"index":0,"detail":['
                               + detail + ']}]}')
        return True, ""

    def get_file(self, guid):
        self.get_file_calls.append(guid)
        name = self.files_by_guid.get(guid)
        if name is None:
            return None, "file not found"
        return {"id": guid, "filename": name}, ""


def _product_key_of(plan):
    """The product a plan attached to, for counting probes per product."""
    pid = (plan.product or {}).get("id")
    return pid if pid is not None else (plan.product or {}).get("code")


PRODUCTS = [
    {"id": 1, "code": "ABC", "name": "Alpha", "files": ["existing-guid"]},
    {"id": 2, "code": "XYZ", "name": "Exwhyzed", "files": []},
    {"id": 3, "code": "A/B", "name": "Slash"},          # no files key at all
    {"id": 4, "code": "P/Q", "name": "PeeQue"},         # collides with P-Q
    {"id": 5, "code": "P-Q", "name": "PeeDashQue"},
]


def make_folder():
    tmp = tempfile.mkdtemp(prefix="skynamo_imgeng_")
    fixtures = {
        "ABC.png": PNG,          # -> product ABC, no sequence
        "ABC_1.png": PNG,        # -> product ABC, seq 1
        "ABC_2.png": PNG,        # -> product ABC, seq 2
        "XYZ.jpg": JPEG,         # -> product XYZ
        "A-B.png": PNG,          # -> product A/B (escaped slash)
        "P-Q.png": PNG,          # -> ambiguous (P/Q and P-Q)
        "NOPE.png": PNG,         # -> no matching product
        "BAD.png": b"not image", # -> unsupported (bad content)
        "DOC.txt": b"whatever",  # -> unsupported (bad extension)
    }
    for name, data in fixtures.items():
        with open(os.path.join(tmp, name), "wb") as f:
            f.write(data)
    return tmp


tmp = make_folder()
try:
    # --- scan: correct status per file, and NO uploads happen ---
    client = FakeClient()
    plans = image_engine.scan_images(PRODUCTS, tmp)
    by_name = {p.filename: p for p in plans}

    assert by_name["ABC.png"].status == STATUS_IMG_PENDING
    assert by_name["ABC.png"].product["id"] == 1
    assert by_name["ABC.png"].sequence is None
    assert by_name["ABC_1.png"].sequence == "1"
    assert by_name["ABC_2.png"].sequence == "2"
    assert by_name["XYZ.jpg"].status == STATUS_IMG_PENDING
    assert by_name["A-B.png"].status == STATUS_IMG_PENDING
    assert by_name["A-B.png"].product_code == "A/B"        # real code, not escaped
    assert by_name["P-Q.png"].status == STATUS_IMG_AMBIGUOUS
    assert by_name["NOPE.png"].status == STATUS_IMG_NO_MATCH
    assert by_name["BAD.png"].status == STATUS_IMG_BAD_FORMAT
    assert by_name["DOC.txt"].status == STATUS_IMG_BAD_FORMAT
    assert client.uploaded == [] and client.attached == []  # scan wrote nothing

    # --- upload: only approved plans, sequence order, existing files kept ---
    report = image_engine.upload_images(client, plans)

    abc_plans = sorted(
        [by_name["ABC.png"], by_name["ABC_1.png"], by_name["ABC_2.png"]],
        key=lambda p: sequence_sort_key(p.sequence))
    for p in abc_plans + [by_name["XYZ.jpg"], by_name["A-B.png"]]:
        assert p.status == STATUS_IMG_UPLOADED, (p.filename, p.status)
        assert p.file_guid

    abc_attaches = [a for a in client.attached if a[0] == "ABC"]
    assert len(abc_attaches) == 1, abc_attaches
    _code, abc_files = abc_attaches[0]
    # Existing GUID preserved at the front, then the three images in seq order.
    assert abc_files == ["existing-guid"] + [p.file_guid for p in abc_plans], abc_files

    # A/B attaches under its real code (with the escaped-slash filename matched)
    ab_attaches = [a for a in client.attached if a[0] == "A/B"]
    assert len(ab_attaches) == 1 and len(ab_attaches[0][1]) == 1

    # Non-matches never uploaded
    for name in ("P-Q.png", "NOPE.png", "BAD.png", "DOC.txt"):
        assert by_name[name].file_guid == ""

    # Report covers every plan (skips/failures included)
    assert len(report) == len(plans)

    # --- attach failure marks the uploaded images failed ---
    client_fail = FakeClient(attach_ok=False)
    plans2 = image_engine.scan_images(PRODUCTS, tmp)
    image_engine.upload_images(client_fail, plans2)
    xyz2 = next(p for p in plans2 if p.filename == "XYZ.jpg")
    assert xyz2.status == STATUS_IMG_UPLOAD_FAILED
    assert "not attached" in xyz2.notes

    # --- upload failure (POST /files) marks the image failed, no attach ---
    client_up = FakeClient(upload_ok=False)
    plans3 = image_engine.scan_images(PRODUCTS, tmp)
    image_engine.upload_images(client_up, plans3)
    xyz3 = next(p for p in plans3 if p.filename == "XYZ.jpg")
    assert xyz3.status == STATUS_IMG_UPLOAD_FAILED and xyz3.file_guid == ""
    assert client_up.attached == []   # nothing attached when uploads all fail

    # --- cancel stops the upload run early ---
    client_c = FakeClient()
    plans4 = image_engine.scan_images(PRODUCTS, tmp)
    calls = {"n": 0}
    def cancel():
        calls["n"] += 1
        return calls["n"] > 1
    image_engine.upload_images(client_c, plans4, should_cancel=cancel)
    assert len(client_c.uploaded) <= 1

    # --- replace_existing wipes the product's prior files ---
    client_r = FakeClient()
    plans_r = image_engine.scan_images(PRODUCTS, tmp)
    by_name_r = {p.filename: p for p in plans_r}
    image_engine.upload_images(client_r, plans_r, replace_existing=True)
    abc_r = [a for a in client_r.attached if a[0] == "ABC"]
    assert len(abc_r) == 1
    # existing-guid is gone; only this run's uploaded GUIDs remain
    assert "existing-guid" not in abc_r[0][1], abc_r[0][1]
    assert all(g.startswith("guid-") for g in abc_r[0][1])
    assert "replaced 1 existing image" in by_name_r["ABC.png"].notes
    # XYZ had no existing files -> no "replaced" note
    assert "replaced" not in by_name_r["XYZ.jpg"].notes
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# ---------------------------------------------------------------------------
# Filing processed images into Successful/ and Failed/
# ---------------------------------------------------------------------------

def contents(folder, *parts):
    """Sorted names directly inside folder/*parts (empty if there is no such dir)."""
    path = os.path.join(folder, *parts)
    return sorted(os.listdir(path)) if os.path.isdir(path) else []


# --- off by default: an ordinary run must not touch the folder ---
f0 = make_folder()
try:
    before = contents(f0)
    plans0 = image_engine.scan_images(PRODUCTS, f0)
    image_engine.upload_images(FakeClient(), plans0)
    assert contents(f0) == before, "upload_images must not move files by default"
    assert contents(f0, IMAGE_FOLDER_SUCCESS) == []
    assert all(p.moved_to == "" for p in plans0)
    assert image_engine.filing_summary(plans0) == {}
finally:
    shutil.rmtree(f0, ignore_errors=True)

# --- move_processed=True files every outcome, and only those ---
f1 = make_folder()
try:
    plans1 = image_engine.scan_images(PRODUCTS, f1)
    by1 = {p.filename: p for p in plans1}
    by1["ABC_2.png"].include = False          # deselected: must stay put
    rows1 = image_engine.upload_images(FakeClient(), plans1,
                                       move_processed=True)
    assert isinstance(rows1, list)            # still returns report rows

    # Uploaded -> Successful
    assert contents(f1, IMAGE_FOLDER_SUCCESS) == [
        "A-B.png", "ABC.png", "ABC_1.png", "XYZ.jpg"], \
        contents(f1, IMAGE_FOLDER_SUCCESS)
    # Everything the run could not upload -> Failed
    assert contents(f1, IMAGE_FOLDER_FAILED) == [
        "BAD.png", "DOC.txt", "NOPE.png", "P-Q.png"], \
        contents(f1, IMAGE_FOLDER_FAILED)
    # The deselected image is all that is left loose in the root
    assert contents(f1) == ["ABC_2.png", IMAGE_FOLDER_FAILED,
                            IMAGE_FOLDER_SUCCESS], contents(f1)
    assert by1["ABC_2.png"].status == STATUS_IMG_PENDING
    assert by1["ABC_2.png"].moved_to == ""

    # moved_to is recorded relative to the image folder, and path follows
    assert by1["ABC.png"].moved_to == os.path.join(IMAGE_FOLDER_SUCCESS,
                                                   "ABC.png")
    assert by1["NOPE.png"].moved_to == os.path.join(IMAGE_FOLDER_FAILED,
                                                    "NOPE.png")
    assert os.path.isfile(by1["ABC.png"].path)
    assert os.path.dirname(by1["ABC.png"].path).endswith(IMAGE_FOLDER_SUCCESS)

    assert image_engine.filing_summary(plans1) == {IMAGE_FOLDER_SUCCESS: 4,
                                                   IMAGE_FOLDER_FAILED: 4}
    # the report carries where each file went
    rows = {r["filename"]: r for r in rows1}
    assert rows["ABC.png"]["moved_to"].endswith("ABC.png")
    assert rows["ABC_2.png"]["moved_to"] == ""

    # a re-scan does not pick the subfolders back up
    assert [os.path.basename(x) for x in collect_image_files(f1)] == ["ABC_2.png"]
finally:
    shutil.rmtree(f1, ignore_errors=True)

# --- a failed upload is filed as Failed, not Successful ---
f2 = make_folder()
try:
    plans2 = image_engine.scan_images(PRODUCTS, f2)
    image_engine.upload_images(FakeClient(upload_ok=False), plans2,
                               move_processed=True)
    assert contents(f2, IMAGE_FOLDER_SUCCESS) == []
    assert "XYZ.jpg" in contents(f2, IMAGE_FOLDER_FAILED)
    assert "ABC.png" in contents(f2, IMAGE_FOLDER_FAILED)
finally:
    shutil.rmtree(f2, ignore_errors=True)

# --- a cancelled run files nothing ---
f3 = make_folder()
try:
    before3 = contents(f3)
    plans3 = image_engine.scan_images(PRODUCTS, f3)
    hits = {"n": 0}
    def cancel3():
        hits["n"] += 1
        return hits["n"] > 1
    image_engine.upload_images(FakeClient(), plans3, move_processed=True,
                               should_cancel=cancel3)
    assert contents(f3) == before3, "a cancelled run must leave the folder alone"
    assert all(p.moved_to == "" for p in plans3)
finally:
    shutil.rmtree(f3, ignore_errors=True)

# --- an earlier run's image is never overwritten ---
f4 = make_folder()
try:
    image_engine.upload_images(FakeClient(),
                               image_engine.scan_images(PRODUCTS, f4),
                               move_processed=True)
    # a new image with a name already used by the first run arrives
    with open(os.path.join(f4, "ABC.png"), "wb") as f:
        f.write(PNG + b"second")
    plans4 = image_engine.scan_images(PRODUCTS, f4)
    image_engine.upload_images(FakeClient(), plans4, move_processed=True)
    assert contents(f4, IMAGE_FOLDER_SUCCESS) == [
        "A-B.png", "ABC (2).png", "ABC.png", "ABC_1.png", "ABC_2.png",
        "XYZ.jpg"], contents(f4, IMAGE_FOLDER_SUCCESS)
    # the newcomer took the suffixed name; the original is untouched
    with open(os.path.join(f4, IMAGE_FOLDER_SUCCESS, "ABC (2).png"), "rb") as f:
        assert f.read().endswith(b"second")
    with open(os.path.join(f4, IMAGE_FOLDER_SUCCESS, "ABC.png"), "rb") as f:
        assert not f.read().endswith(b"second")
    assert next(p for p in plans4 if p.filename == "ABC.png").moved_to == \
        os.path.join(IMAGE_FOLDER_SUCCESS, "ABC (2).png")
finally:
    shutil.rmtree(f4, ignore_errors=True)

# --- a move that cannot happen is noted, never raised ---
f5 = make_folder()
try:
    plans5 = image_engine.scan_images(PRODUCTS, f5)
    gone = next(p for p in plans5 if p.filename == "NOPE.png")
    os.remove(gone.path)                       # vanished between scan and filing
    # block the Successful/ folder with a plain file of the same name
    with open(os.path.join(f5, IMAGE_FOLDER_SUCCESS), "wb") as f:
        f.write(b"not a directory")
    image_engine.upload_images(FakeClient(), plans5, move_processed=True)
    assert "no longer there" in gone.notes, gone.notes
    assert gone.moved_to == ""
    blocked = next(p for p in plans5 if p.filename == "ABC.png")
    assert "could not file the image" in blocked.notes, blocked.notes
    assert blocked.moved_to == ""
    assert os.path.isfile(blocked.path), "a failed move must leave the file put"
    # the Failed side was unaffected by the Successful side's problem
    assert "P-Q.png" in contents(f5, IMAGE_FOLDER_FAILED)
finally:
    shutil.rmtree(f5, ignore_errors=True)

# --- file_processed_images stands alone and reports what it filed ---
f6 = make_folder()
try:
    plans6 = image_engine.scan_images(PRODUCTS, f6)
    events = []
    counts = image_engine.file_processed_images(
        plans6, on_progress=events.append)
    # nothing was uploaded, so every matched image is still pending and stays
    assert counts == {IMAGE_FOLDER_FAILED: 4}, counts
    assert contents(f6, IMAGE_FOLDER_FAILED) == [
        "BAD.png", "DOC.txt", "NOPE.png", "P-Q.png"]
    assert contents(f6, IMAGE_FOLDER_SUCCESS) == []
    assert {e["phase"] for e in events} == {"filing"}
    assert [e["index"] for e in events] == [1, 2, 3, 4]
    assert all(e["total"] == 4 for e in events)
finally:
    shutil.rmtree(f6, ignore_errors=True)

# --- uploads are linked to their product by a shared transaction_id ---
# "The transaction id associated with files in order to link files to a
# product". Without it the guid never resolves: GET /files/{guid} 404s and the
# patch answers "P023: File guid ... not found".
f_t = make_folder()
try:
    strict = FakeClient(require_transaction=True, require_product_id=True)
    plans_t = image_engine.scan_images(PRODUCTS, f_t)
    image_engine.upload_images(strict, plans_t)
    by_t = {p.filename: p for p in plans_t}
    assert by_t["ABC.png"].status == STATUS_IMG_UPLOADED, by_t["ABC.png"].notes
    assert by_t["XYZ.jpg"].status == STATUS_IMG_UPLOADED

    # every upload carried one
    assert strict.upload_transactions, strict.upload_transactions
    assert all(t is not None for t in strict.upload_transactions)
    # so did every attach
    assert all(t is not None for t in strict.attach_transactions)

    # ABC's three images share one transaction, and it is the one its patch used
    abc_guids = [by_t[n].file_guid for n in ("ABC.png", "ABC_1.png", "ABC_2.png")]
    abc_txns = {strict.guid_transaction[g] for g in abc_guids}
    assert len(abc_txns) == 1, abc_txns
    abc_attach = [(c, t) for (c, _pid), t
                  in zip(strict.attach_keys, strict.attach_transactions)
                  if c == "ABC"]
    assert abc_attach and abc_attach[0][1] == abc_txns.pop(), abc_attach

    # different products do NOT share one: a patch links "the files of this
    # transaction", so sharing could attach another product's images too
    assert len(set(strict.attach_transactions)) == \
        len(strict.attach_transactions), strict.attach_transactions

    # and the ids are plausible integers
    assert all(isinstance(t, int) and 0 < t < 2 ** 31
               for t in strict.upload_transactions)

    # regression: an engine that forgets the transaction gets the real P023
    plans_u = image_engine.scan_images(PRODUCTS, f_t)
    unlinked = FakeClient(require_transaction=True)
    for plan in plans_u:
        if plan.include:
            plan.include = True
    # simulate the old behaviour by patching the client call to drop the id
    real_attach = unlinked.attach_files
    unlinked.attach_files = (
        lambda code, files, product_id=None, transaction_id=None:
        real_attach(code, files, product_id=product_id, transaction_id=None))
    image_engine.upload_images(unlinked, plans_u)
    broken = [p for p in plans_u if p.status == STATUS_IMG_UPLOAD_FAILED]
    assert broken, "dropping the transaction must fail the attach"
    assert "P023" in broken[0].error, broken[0].error
    assert len({p.error for p in broken}) == 1     # still one grouped cause
finally:
    shutil.rmtree(f_t, ignore_errors=True)

# --- an API error groups by cause, not by the ids it quotes ---
# The real body from a live run: one message per offending guid, each quoting
# the guid. Grouping on it verbatim reported 51 failures as 17 problems.
REAL_P023 = ('{"message":"Some errors occurred","errors":[{"index":0,"detail":'
             '["P023: File guid \'0102553e-f36b-1410-8567-009b0ab1b62b\' not '
             'found.","P023: File guid \'0802553e-f36b-1410-8567-009b0ab1b62b\''
             ' not found.","P023: File guid \'0f02553e-f36b-1410-8567-'
             '009b0ab1b62b\' not found."]}]}')
ONE_P023 = ('{"errors":[{"index":0,"detail":["P023: File guid '
            '\'aa02553e-f36b-1410-8567-009b0ab1b62b\' not found."]}]}')

three = image_engine.stable_cause(REAL_P023)
one = image_engine.stable_cause(ONE_P023)
assert three == one, (three, one)          # scale must not create new causes
assert "P023" in three and "not found" in three
for guid_part in ("0102553e", "0802553e", "0f02553e", "aa02553e"):
    assert guid_part not in three, three
assert image_engine.stable_cause(
    '{"errors":["F002: Content hash is required."]}') == \
    "F002: Content hash is required"
# no coded message: quoted values still go, and the text is capped
assert image_engine.stable_cause("timeout for 'ABC.png'") == "timeout for '..'"
assert len(image_engine.stable_cause("x" * 500)) == 200
assert image_engine.stable_cause(None) == ""

# --- an attach failure says whether the uploaded file actually exists ---
# "File guid not found" means either the upload did not store the file or the
# patch rejects a guid that does exist. These need opposite fixes.
f_p = make_folder()
try:
    # (a) the file cannot be read back -> the upload did not store it
    lost = FakeClient(attach_ok=False)          # nothing in files_by_guid
    plans_a = image_engine.scan_images(PRODUCTS, f_p)
    image_engine.upload_images(lost, plans_a)
    failed_a = [p for p in plans_a if p.status == STATUS_IMG_UPLOAD_FAILED]
    assert failed_a
    assert all("cannot be read back" in p.error for p in failed_a), \
        failed_a[0].error
    # every product's failure collapses to one cause
    causes = {p.error for p in failed_a}
    assert len(causes) == 1, causes
    # probed once per product, not once per image
    assert len(lost.get_file_calls) == len({_product_key_of(p) for p in failed_a})

    # (b) the file does exist -> the patch is rejecting a valid guid
    present = FakeClient(attach_ok=False,
                         files_by_guid={f"guid-{n}": f"f{n}.png"
                                        for n in range(1, 12)})
    plans_b = image_engine.scan_images(PRODUCTS, f_p)
    image_engine.upload_images(present, plans_b)
    failed_b = [p for p in plans_b if p.status == STATUS_IMG_UPLOAD_FAILED]
    assert failed_b
    assert all("does exist" in p.error for p in failed_b), failed_b[0].error
    assert len({p.error for p in failed_b}) == 1

    # the specifics stay in notes, where they belong
    assert "attach boom" in failed_b[0].notes

    # a probe that raises must not turn a failure into a crash
    class Exploding(FakeClient):
        def get_file(self, guid):
            raise RuntimeError("boom")

    plans_c = image_engine.scan_images(PRODUCTS, f_p)
    image_engine.upload_images(Exploding(attach_ok=False), plans_c)
    failed_c = [p for p in plans_c if p.status == STATUS_IMG_UPLOAD_FAILED]
    assert failed_c and all("uploaded but not attached" in p.error
                            for p in failed_c)
finally:
    shutil.rmtree(f_p, ignore_errors=True)

# --- failure reasons are grouped, so a bulk failure reads as one line ---
f_r = make_folder()
try:
    plans_r2 = image_engine.scan_images(PRODUCTS, f_r)
    # every upload fails the same way - the 1003-images-all-failed case
    image_engine.upload_images(FakeClient(upload_ok=False), plans_r2)
    groups = image_engine.failure_reasons(plans_r2)
    assert groups, groups
    # commonest first, and each entry is (reason, count, example)
    counts = [count for _reason, count, _eg in groups]
    assert counts == sorted(counts, reverse=True), counts
    for reason, count, example in groups:
        assert isinstance(reason, str) and reason
        assert count >= 1
        assert example
    # the shared upload failure collapses into one entry covering 5 images
    boom = [g for g in groups if "upload boom" in g[0]]
    assert len(boom) == 1, boom           # one entry, not one per product
    assert boom[0][1] == 5, boom          # ABC x3, XYZ, A-B
    # the scan-time problems are grouped too, each with its own reason
    # each cause is generic - no filename or code inside it, or it would not
    # group across images
    reasons = " | ".join(r for r, _c, _e in groups)
    assert "No product on this instance has a code matching" in reasons
    assert "not a valid PNG or JPEG" in reasons
    assert "Unsupported file extension" in reasons
    assert "more than one product code" in reasons
    for reason, _count, _eg in groups:
        for specific in ("NOPE", "ABC.png", "P-Q", "Alpha", "'"):
            assert specific not in reason, (reason, specific)
    # a plan with neither cause nor note still names its status, so a failure
    # can never show up as an empty reason
    plans_r2[0].notes = ""
    plans_r2[0].error = ""
    plans_r2[0].status = STATUS_IMG_UPLOAD_FAILED
    blank = [g for g in image_engine.failure_reasons(plans_r2)
             if "no reason recorded" in g[0]]
    assert blank, "a reasonless failure must still be reported"
    # a clean run has nothing to report
    plans_ok = image_engine.scan_images([PRODUCTS[0]], f_r)
    only_abc = [p for p in plans_ok if p.filename == "ABC.png"]
    assert image_engine.failure_reasons(only_abc) == []
finally:
    shutil.rmtree(f_r, ignore_errors=True)

# --- the attach must identify the product by id, not just by code ---
# The live API rejected a ProductPatch keyed only on code, so every image
# uploaded and then failed to attach. A fake that accepts anything hid it.
f_id = make_folder()
try:
    strict = FakeClient(require_product_id=True)
    plans_id = image_engine.scan_images(PRODUCTS, f_id)
    image_engine.upload_images(strict, plans_id)
    by_id = {p.filename: p for p in plans_id}
    assert by_id["ABC.png"].status == STATUS_IMG_UPLOADED, by_id["ABC.png"].notes
    assert by_id["XYZ.jpg"].status == STATUS_IMG_UPLOADED
    # every attach carried the product's id
    assert all(pid is not None for _code, pid in strict.attach_keys), \
        strict.attach_keys
    assert ("ABC", 1) in strict.attach_keys, strict.attach_keys
    assert ("A/B", 3) in strict.attach_keys, strict.attach_keys

    # a product that genuinely has no id still attaches, by code
    no_id = [{"code": "NOID", "name": "Idless"}]
    folder_noid = tempfile.mkdtemp(prefix="skynamo_noid_")
    try:
        with open(os.path.join(folder_noid, "NOID.png"), "wb") as f:
            f.write(PNG)
        lax = FakeClient()
        plans_noid = image_engine.scan_images(no_id, folder_noid)
        image_engine.upload_images(lax, plans_noid)
        assert lax.attach_keys == [("NOID", None)], lax.attach_keys
        assert plans_noid[0].status == STATUS_IMG_UPLOADED
    finally:
        shutil.rmtree(folder_noid, ignore_errors=True)
finally:
    shutil.rmtree(f_id, ignore_errors=True)

# --- filing twice must not nest the subfolders ---
f8 = make_folder()
try:
    plans8 = image_engine.scan_images(PRODUCTS, f8)
    # An uploaded plan is still `writable`, so a second Upload click re-runs the
    # whole thing over the same plans. Filing has to be idempotent per plan.
    image_engine.upload_images(FakeClient(), plans8, move_processed=True)
    first = {p.filename: p.moved_to for p in plans8}
    image_engine.upload_images(FakeClient(), plans8, move_processed=True)
    assert {p.filename: p.moved_to for p in plans8} == first
    assert not os.path.exists(os.path.join(f8, IMAGE_FOLDER_SUCCESS,
                                           IMAGE_FOLDER_SUCCESS))
    assert not os.path.exists(os.path.join(f8, IMAGE_FOLDER_FAILED,
                                           IMAGE_FOLDER_FAILED))
    assert contents(f8, IMAGE_FOLDER_SUCCESS) == [
        "A-B.png", "ABC.png", "ABC_1.png", "ABC_2.png", "XYZ.jpg"]
    assert image_engine.filing_failures(plans8) == []
finally:
    shutil.rmtree(f8, ignore_errors=True)

# --- filing_failures reports only real move failures ---
f9 = make_folder()
try:
    # filing not requested at all -> not a failure, even though nothing moved
    plans9 = image_engine.scan_images(PRODUCTS, f9)
    image_engine.upload_images(FakeClient(), plans9)
    assert image_engine.filing_failures(plans9) == []
    assert all(p.filing_error == "" for p in plans9)

    # a genuine failure is reported, and only that plan
    plans9b = image_engine.scan_images(PRODUCTS, f9)
    doomed = next(p for p in plans9b if p.filename == "NOPE.png")
    os.remove(doomed.path)
    image_engine.upload_images(FakeClient(), plans9b, move_processed=True)
    assert [p.filename for p in image_engine.filing_failures(plans9b)] == \
        ["NOPE.png"]
    assert doomed.filing_error and "no longer there" in doomed.filing_error
finally:
    shutil.rmtree(f9, ignore_errors=True)

# --- a shutil.Error from the move is reported, never raised ---
f10 = make_folder()
real_move = image_engine.shutil.move
try:
    def boom(src, dst):
        raise shutil.Error("destination already exists")
    image_engine.shutil.move = boom
    plans10 = image_engine.scan_images(PRODUCTS, f10)
    image_engine.upload_images(FakeClient(), plans10, move_processed=True)
    stuck = image_engine.filing_failures(plans10)
    assert stuck, "a shutil.Error must be caught and reported, not raised"
    assert all("could not file the image" in p.filing_error for p in stuck)
    assert all(p.moved_to == "" for p in stuck)
finally:
    image_engine.shutil.move = real_move
    shutil.rmtree(f10, ignore_errors=True)

# --- unique_destination never returns an occupied path ---
f7 = tempfile.mkdtemp(prefix="skynamo_uniq_")
try:
    assert unique_destination(f7, "a.png") == os.path.join(f7, "a.png")
    open(os.path.join(f7, "a.png"), "wb").close()
    assert unique_destination(f7, "a.png") == os.path.join(f7, "a (2).png")
    open(os.path.join(f7, "a (2).png"), "wb").close()
    assert unique_destination(f7, "a.png") == os.path.join(f7, "a (3).png")
    open(os.path.join(f7, "plain"), "wb").close()   # no extension
    assert unique_destination(f7, "plain") == os.path.join(f7, "plain (2)")
finally:
    shutil.rmtree(f7, ignore_errors=True)


# ===========================================================================
# Parallel uploads: several products at once, each product still in order
# ===========================================================================
import base64 as _b64          # noqa: E402
import io as _io               # noqa: E402
import threading               # noqa: E402

from skynamo_geo.client import CANCELLED, content_hash_b64   # noqa: E402
from skynamo_geo.config import (                              # noqa: E402
    IMAGE_SHRINK_OVER_BYTES, IMAGE_UPLOAD_WORKERS,
)

MANY = [{"id": 100 + i, "code": f"P{i}", "name": f"Prod {i}", "files": []}
        for i in range(8)]


def many_folder(images_per_product=2, data=PNG):
    tmp = tempfile.mkdtemp(prefix="skynamo_par_")
    for product in MANY:
        for seq in range(1, images_per_product + 1):
            with open(os.path.join(tmp, f"{product['code']}_{seq}.png"),
                      "wb") as f:
                f.write(data)
    return tmp


class Concurrency(FakeClient):
    """Counts how many uploads are in flight at once, and on which threads."""

    def __init__(self, hold=0.05, **kw):
        super().__init__(**kw)
        self.lock = threading.Lock()
        self.in_flight = 0
        self.peak = 0
        self.hold = threading.Event()
        self.hold_for = hold
        self.order_by_product = {}

    def upload_file(self, filename, content_b64, content_hash=None,
                    transaction_id=None, should_cancel=None):
        with self.lock:
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            self.order_by_product.setdefault(filename.split("_")[0],
                                             []).append(filename)
        self.hold.wait(self.hold_for)     # long enough for the others to start
        try:
            return super().upload_file(filename, content_b64, content_hash,
                                       transaction_id)
        finally:
            with self.lock:
                self.in_flight -= 1


fp = many_folder()
try:
    assert IMAGE_UPLOAD_WORKERS == 4
    par = Concurrency(require_product_id=True, require_transaction=True)
    plans_p = image_engine.scan_images(MANY, fp)
    events = []
    caller = threading.current_thread()
    seen_threads = set()

    def record(ev):
        seen_threads.add(threading.current_thread())
        events.append(ev)

    image_engine.upload_images(par, plans_p, on_progress=record)
    assert par.peak == IMAGE_UPLOAD_WORKERS, par.peak
    assert all(p.status == STATUS_IMG_UPLOADED for p in plans_p), \
        [(p.filename, p.status, p.notes) for p in plans_p]
    # every product patched once, with its own images, under its own transaction
    assert sorted(c for c, _ in par.attached) == sorted(p["code"] for p in MANY)
    assert len(set(par.attach_transactions)) == len(MANY)
    # within a product, images still go up in sequence order
    for code, names in par.order_by_product.items():
        assert names == [f"{code}_1.png", f"{code}_2.png"], names
    # progress: only ever on the caller's thread, numbered 1..N without gaps
    assert seen_threads == {caller}, seen_threads
    assert [e["index"] for e in events] == list(range(1, 17)), events
    assert all(e["total"] == 16 and e["phase"] == "upload" for e in events)

    # workers=1 is the old one-at-a-time behaviour
    one = Concurrency()
    image_engine.upload_images(one, image_engine.scan_images(MANY, fp),
                               workers=1)
    assert one.peak == 1 and len(one.attached) == len(MANY)

    # --- cancel: nothing new starts, and nothing uploaded is left unattached --
    stop = threading.Event()

    class StopAfterThree(Concurrency):
        def upload_file(self, *a, **kw):
            result = super().upload_file(*a, **kw)
            if len(self.uploaded) >= 3:
                stop.set()
            return result

    sc = StopAfterThree()
    plans_c = image_engine.scan_images(MANY, fp)
    image_engine.upload_images(sc, plans_c, should_cancel=stop.is_set,
                               move_processed=True)
    sent = len(sc.uploaded)
    assert 3 <= sent <= 3 + IMAGE_UPLOAD_WORKERS, sent
    attached_guids = {g for _c, files in sc.attached for g in files}
    sent_guids = {p.file_guid for p in plans_c if p.file_guid}
    assert sent_guids == attached_guids, "an uploaded image left to expire"
    assert all(p.status == STATUS_IMG_UPLOADED for p in plans_c if p.file_guid)
    assert sum(p.status == STATUS_IMG_PENDING for p in plans_c) == 16 - sent
    assert not os.path.isdir(os.path.join(fp, IMAGE_FOLDER_SUCCESS)), \
        "a cancelled run files nothing"

    # cancelled while waiting out a 429: the image was not sent, so it stays
    # pending (not failed), and the product's earlier images are still attached
    class CancelledMidWait(FakeClient):
        def upload_file(self, filename, *a, **kw):
            if filename == "P0_2.png":
                return None, CANCELLED
            return super().upload_file(filename, *a, **kw)

    cw = CancelledMidWait()
    plans_w = image_engine.scan_images(MANY[:1], fp)
    image_engine.upload_images(cw, plans_w)
    by = {p.filename: p for p in plans_w}
    assert by["P0_1.png"].status == STATUS_IMG_UPLOADED
    assert by["P0_2.png"].status == STATUS_IMG_PENDING, by["P0_2.png"].status
    assert by["P0_2.png"].error == ""
    assert cw.attached == [("P0", [by["P0_1.png"].file_guid])]

    # a worker that crashes surfaces in the caller, as it always did
    class Crashes(FakeClient):
        def upload_file(self, *a, **kw):
            raise RuntimeError("bug in a worker")

    try:
        image_engine.upload_images(Crashes(), image_engine.scan_images(MANY, fp))
        raise AssertionError("a worker's exception was swallowed")
    except RuntimeError as exc:
        assert "bug in a worker" in str(exc)
finally:
    shutil.rmtree(fp, ignore_errors=True)


# ===========================================================================
# Shrinking photos over 1.5 MB before upload
# ===========================================================================
from PIL import Image  # noqa: E402

photo = Image.merge("RGB", [Image.linear_gradient("L").resize((4000, 3000)),
                            Image.effect_noise((4000, 3000), 40),
                            Image.linear_gradient("L").resize((4000, 3000))])
buf = _io.BytesIO()
photo.save(buf, "JPEG", quality=98)
BIG = buf.getvalue()
assert len(BIG) > IMAGE_SHRINK_OVER_BYTES

fs = tempfile.mkdtemp(prefix="skynamo_shrink_")
try:
    with open(os.path.join(fs, "ABC.jpg"), "wb") as f:
        f.write(BIG)
    with open(os.path.join(fs, "XYZ.png"), "wb") as f:
        f.write(PNG)                                  # tiny - untouched

    class Hashes(FakeClient):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.hashes = {}

        def upload_file(self, filename, content_b64, content_hash=None,
                        transaction_id=None, should_cancel=None):
            self.hashes[filename] = content_hash
            return super().upload_file(filename, content_b64, content_hash,
                                       transaction_id)

    hc = Hashes()
    plans_s = image_engine.scan_images(PRODUCTS, fs)
    image_engine.upload_images(hc, plans_s)
    sent = {name: _b64.b64decode(c) for name, c in hc.uploaded}
    by = {p.filename: p for p in plans_s}

    assert len(sent["ABC.jpg"]) <= IMAGE_SHRINK_OVER_BYTES
    assert Image.open(_io.BytesIO(sent["ABC.jpg"])).format == "JPEG"
    assert hc.hashes["ABC.jpg"] == content_hash_b64(sent["ABC.jpg"]), \
        "the hash must be of the bytes actually sent"
    assert "shrunk from" in by["ABC.jpg"].notes, by["ABC.jpg"].notes
    assert by["ABC.jpg"].status == STATUS_IMG_UPLOADED
    assert (by["ABC.jpg"].original_bytes, by["ABC.jpg"].uploaded_bytes) == \
        (len(BIG), len(sent["ABC.jpg"]))
    with open(os.path.join(fs, "ABC.jpg"), "rb") as f:
        assert f.read() == BIG, "the file in the folder is never changed"

    assert sent["XYZ.png"] == PNG and "shrunk" not in by["XYZ.png"].notes
    assert hc.hashes["XYZ.png"] == content_hash_b64(PNG)

    line = image_engine.shrink_summary(plans_s)
    assert line.startswith("Shrank 1 photo(s) over 1.5 MB before uploading: ")
    assert "unchanged" in line, line
    assert image_engine.shrink_summary(image_engine.scan_images(PRODUCTS, fs)) \
        == "", "nothing uploaded yet, nothing to say"

    # shrink_over=0 sends every file exactly as it is
    raw = Hashes()
    plans_raw = image_engine.scan_images(PRODUCTS, fs)
    image_engine.upload_images(raw, plans_raw, shrink_over=0)
    assert dict(raw.uploaded)["ABC.jpg"] == _b64.b64encode(BIG).decode("ascii")
    assert image_engine.shrink_summary(plans_raw) == ""
finally:
    shutil.rmtree(fs, ignore_errors=True)


# --- The API key's daily call limit: ask for another key, carry on ---------
import time as _time
from skynamo_geo.client import QUOTA_EXHAUSTED
LIMIT_NOT_ATTACHED = image_engine.LIMIT_NOT_ATTACHED_NOTE


class Quota(Concurrency):
    """A key allows `allowance[key]` calls; then every call answers
    QUOTA_EXHAUSTED, as API Gateway does, until set_api_key swaps it."""

    def __init__(self, allowance, **kw):
        super().__init__(hold=0.02, **kw)
        self.allowance = dict(allowance)
        self.key = next(iter(self.allowance))
        self.used = {k: 0 for k in self.allowance}
        self.refused = 0
        self.key_lock = threading.Lock()

    def set_api_key(self, key):
        with self.key_lock:
            self.key = key

    def _spend(self):
        with self.key_lock:
            if self.used[self.key] >= self.allowance[self.key]:
                self.refused += 1
                return False
            self.used[self.key] += 1
            return True

    def upload_file(self, *a, **kw):
        if not self._spend():
            return None, QUOTA_EXHAUSTED
        return super().upload_file(*a, **kw)

    def attach_files(self, *a, **kw):
        if not self._spend():
            return False, QUOTA_EXHAUSTED
        return super().attach_files(*a, **kw)


def asker(client, keys):
    """A renew_key that hands out `keys` in turn, then refuses."""
    asked = []

    def renew():
        asked.append(threading.current_thread())
        if not keys:
            return False
        client.set_api_key(keys.pop(0))
        return True
    return renew, asked


fq = many_folder()
try:
    # A new key: asked once (four workers hit the limit together), on the
    # caller's thread, and every image ends up uploaded and attached.
    qc = Quota({"k0": 5, "k1": 1000}, require_product_id=True,
               require_transaction=True)
    renew, asked = asker(qc, ["k1"])
    plans_q = image_engine.scan_images(MANY, fq)
    image_engine.upload_images(qc, plans_q, renew_key=renew)
    assert asked == [threading.current_thread()], asked
    assert all(p.status == STATUS_IMG_UPLOADED for p in plans_q), \
        [(p.filename, p.status, p.notes) for p in plans_q]
    assert not any(p.held_by_limit for p in plans_q)
    assert len(qc.attached) == len(MANY) and qc.refused >= 1
    assert image_engine.limit_summary(plans_q) == ""
    # the request that hit the limit was sent again, not lost or doubled
    names = sorted(n for n, _c in qc.uploaded)
    assert names == sorted(p.filename for p in plans_q), names

    # The new key runs out too: asked again, and still nothing fails.
    qc2 = Quota({"k0": 5, "k1": 6, "k2": 1000})
    renew2, asked2 = asker(qc2, ["k1", "k2"])
    plans_q2 = image_engine.scan_images(MANY, fq)
    image_engine.upload_images(qc2, plans_q2, renew_key=renew2)
    assert len(asked2) == 2, asked2
    assert all(p.status == STATUS_IMG_UPLOADED for p in plans_q2)

    # No new key: nothing is marked failed. Done images are filed; the rest
    # stay pending, flagged, and in the folder for the next run - including
    # images that uploaded but could not be attached (they would expire).
    for give in ("refuse", "none"):
        qc3 = Quota({"k0": 7})
        renew3, asked3 = asker(qc3, [])
        plans_q3 = image_engine.scan_images(MANY, fq)
        started = _time.monotonic()
        # one product at a time, so 7 calls = two whole products (2 uploads
        # + 1 patch each) and one upload whose patch never goes through
        image_engine.upload_images(
            qc3, plans_q3, move_processed=True, workers=1,
            renew_key=renew3 if give == "refuse" else None)
        assert _time.monotonic() - started < 10, "stuck at the limit"
        assert len(asked3) == (1 if give == "refuse" else 0)
        done = [p for p in plans_q3 if p.status == STATUS_IMG_UPLOADED]
        held = [p for p in plans_q3 if p.held_by_limit]
        assert len(done) == 4 and len(held) == 12, (give, len(done),
                                                    len(held))
        assert sum(LIMIT_NOT_ATTACHED in p.notes for p in held) == 1
        assert not any(p.status == STATUS_IMG_UPLOAD_FAILED for p in plans_q3)
        assert all(p.status == STATUS_IMG_PENDING and not p.file_guid
                   and "daily call limit" in p.notes for p in held)
        assert len(done) + len(held) == 16
        assert "16" not in image_engine.limit_summary(plans_q3)
        assert str(len(held)) in image_engine.limit_summary(plans_q3)
        # filed: the done ones moved; the held ones are still where they were
        assert all(p.moved_to for p in done)
        for p in held:
            assert os.path.exists(p.path) and not p.moved_to, p.filename
        assert not os.path.isdir(os.path.join(fq, IMAGE_FOLDER_FAILED))
        # put the moved files back for the next round
        ok_dir = os.path.join(fq, IMAGE_FOLDER_SUCCESS)
        for name in os.listdir(ok_dir):
            shutil.move(os.path.join(ok_dir, name), os.path.join(fq, name))
        os.rmdir(ok_dir)

    # Cancel while the new key is being asked for: stops, nothing hangs.
    stop_q = threading.Event()
    qc4 = Quota({"k0": 3})

    def renew_cancelled():
        stop_q.set()               # the user pressed Cancel instead
        return False
    plans_q4 = image_engine.scan_images(MANY, fq)
    image_engine.upload_images(qc4, plans_q4, should_cancel=stop_q.is_set,
                               renew_key=renew_cancelled)
    assert not any(p.status == STATUS_IMG_UPLOAD_FAILED for p in plans_q4)
finally:
    shutil.rmtree(fq, ignore_errors=True)


# --- list_attached_images: resolves names, no writes, flags fetch failures ---
prod = {"id": 9, "code": "ATT", "name": "Attached",
        "files": ["g1", "g2", "gX"]}
lc = FakeClient(files_by_guid={"g1": "front.png", "g2": "back.jpg"})
attached = image_engine.list_attached_images(lc, prod)
assert lc.attached == []                      # listing writes nothing
assert [a.filename for a in attached] == ["front.png", "back.jpg", "(unknown)"]
assert attached[0].status == STATUS_ATT_LOADED
assert attached[2].status == STATUS_ATT_FETCH_FAILED   # gX not resolvable

# --- delete_selected_images: detaches only the ticked GUIDs in one PATCH ---
dc = FakeClient(files_by_guid={"g1": "front.png", "g2": "back.jpg"})
imgs = image_engine.list_attached_images(dc, prod)
imgs[1].delete = True                         # remove "back.jpg" (g2)
rows = image_engine.delete_selected_images(dc, prod, imgs)
assert len(dc.attached) == 1
_code, kept = dc.attached[0]
assert kept == ["g1", "gX"], kept             # g2 dropped, others kept in order
assert imgs[1].status == STATUS_ATT_DELETED
assert imgs[0].status == STATUS_ATT_LOADED    # untouched
assert len(rows) == 3                         # report covers every image

# Nothing ticked -> no PATCH is issued at all
dc2 = FakeClient(files_by_guid={"g1": "front.png"})
imgs2 = image_engine.list_attached_images(dc2, {"id": 9, "code": "ATT",
                                                "files": ["g1"]})
image_engine.delete_selected_images(dc2, prod, imgs2)
assert dc2.attached == []

# Delete failure marks the removed image failed
fc = FakeClient(attach_ok=False, files_by_guid={"g1": "front.png"})
fimgs = image_engine.list_attached_images(fc, {"id": 9, "code": "ATT",
                                               "files": ["g1"]})
fimgs[0].delete = True
image_engine.delete_selected_images(fc, prod, fimgs)
assert fimgs[0].status == STATUS_ATT_DELETE_FAILED

print("All image engine tests passed")
