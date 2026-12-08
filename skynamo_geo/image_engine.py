"""Product-image import engine - UI-agnostic.

Two phases, mirroring engine.py so any front-end can preview-then-commit:
  1. scan_images(...)   -> builds ImagePlans (matches files to products, no uploads)
  2. upload_images(...) -> POSTs each approved image to /files and attaches the
                           returned GUID to its product via PATCH /products,
                           then optionally files each processed image into a
                           Successful/ or Failed/ subfolder

The same shape backs managing images already on a product:
  1. list_attached_images(...)   -> resolves a product's file GUIDs to names, no writes
  2. delete_selected_images(...) -> re-PATCHes the product's files list without the
                                    removed GUIDs (Skynamo has no delete endpoint, so
                                    "remove" means detach from the product)

Everything reports progress via on_progress(event) and can be aborted via
should_cancel(), the same contracts the GUI worker thread already drives.
"""

import base64
import os
import queue
import random
import re
import shutil
import threading
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from . import reports
from .client import CANCELLED, QUOTA_EXHAUSTED, content_hash_b64
from .image_shrink import format_size, shrink_image
from .reports import summarize  # re-exported: callers use image_engine.summarize
from .reports import (  # shared; see reports.py
    append_note as _append_note, never_cancel as _never_cancel,
    noop as _noop,
)
from .config import (
    ATTACHED_IMAGE_REPORT_FIELDNAMES, IMAGE_FAILURE_STATUSES,
    IMAGE_FOLDER_BY_STATUS, IMAGE_SHRINK_OVER_BYTES, IMAGE_UPLOAD_WORKERS,
    IMAGE_REPORT_FIELDNAMES, STATUS_ATT_DELETE_FAILED, STATUS_ATT_DELETED,
    STATUS_ATT_FETCH_FAILED, STATUS_ATT_LOADED, STATUS_IMG_AMBIGUOUS,
    STATUS_IMG_BAD_FORMAT, STATUS_IMG_NO_MATCH, STATUS_IMG_PENDING,
    STATUS_IMG_UPLOAD_FAILED, STATUS_IMG_UPLOADED,
)
from .products import (
    build_code_index, collect_image_files, has_allowed_extension,
    parse_image_stem, product_code, sequence_sort_key, sniff_image_format,
    unique_destination,
)


def _product_key(product):
    """Stable identity for grouping plans by product (id, else code)."""
    pid = product.get("id")
    return pid if pid is not None else product_code(product)


def new_transaction_id():
    """A fresh id for linking one product's uploads to that product.

    The API takes an integer and only needs it to be unique enough that two
    concurrent runs do not collide, so a random 31-bit value is plenty. One per
    product: the patch links "the files of this transaction" to a single
    product, so sharing one across products could attach every product's images
    to whichever is patched first.
    """
    return random.randrange(1, 2 ** 31)


def _dedupe(seq):
    """List with duplicates removed, order preserved."""
    seen = set()
    out = []
    for item in seq:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


class ImagePlan:
    """One image file's matching outcome and intended upload."""

    def __init__(self, path):
        self.path = path
        self.filename = os.path.basename(path)
        self.product_code = ""      # matched code, or best-guess base
        self.sequence = None
        self.product = None         # matched product dict, or None
        self.file_guid = ""         # set after a successful upload
        self.status = ""            # a STATUS_IMG_* value
        self.notes = ""
        self.include = False        # whether upload_images should process it
        self.moved_to = ""          # "Successful/ABC.png" once filed away
        self.filing_error = ""      # why the move failed, if it did
        self.original_bytes = 0     # size on disk, once read for upload
        self.uploaded_bytes = 0     # size sent - smaller if it was shrunk
        # Left pending because the API key's daily call limit ran out and no
        # other key was given. Not a failure: it stays in the folder for the
        # next run.
        self.held_by_limit = False
        # Why this image failed, with no per-image specifics in it, so a bulk
        # failure groups into one line. The specifics stay in `notes`.
        self.error = ""

    @property
    def writable(self):
        return self.product is not None and self.status in (
            STATUS_IMG_PENDING, STATUS_IMG_UPLOADED)

    @property
    def product_name(self):
        return (self.product or {}).get("name", "") if self.product else ""

    def to_report_row(self):
        return {
            "filename": self.filename,
            "product_code": self.product_code,
            "matched_product": self.product_name,
            "sequence": self.sequence or "",
            "status": self.status,
            "moved_to": self.moved_to,
            "notes": self.notes,
        }


def scan_images(products, folder, on_progress=_noop, should_cancel=_never_cancel):
    """Match every file in folder to a product. Performs NO uploads.

    Each file becomes an ImagePlan whose status records whether it matched a
    product, matched none, matched several (ambiguous), or isn't a supported
    image at all.
    """
    index = build_code_index(products)
    files = collect_image_files(folder)
    total = len(files)
    plans = []
    for i, path in enumerate(files, 1):
        if should_cancel():
            break
        plan = ImagePlan(path)
        stem, _ext = os.path.splitext(plan.filename)
        base, sequence, full_stem = parse_image_stem(stem)
        plan.product_code = base

        if not has_allowed_extension(path):
            plan.status = STATUS_IMG_BAD_FORMAT
            plan.notes = "Unsupported file extension (expected .png/.jpg/.jpeg)"
            plan.error = plan.notes
        elif sniff_image_format(path) is None:
            plan.status = STATUS_IMG_BAD_FORMAT
            plan.notes = "File is not a valid PNG or JPEG"
            plan.error = plan.notes
        else:
            # Prefer a literal code (the whole stem), then fall back to the
            # base with a stripped sequence marker.
            matches = None
            for candidate, seq in ((full_stem, None), (base, sequence)):
                hit = index.get(candidate.casefold())
                if hit:
                    matches = hit
                    plan.sequence = seq
                    break
            if not matches:
                plan.status = STATUS_IMG_NO_MATCH
                plan.notes = f"No product with code matching '{stem}'"
                plan.error = ("No product on this instance has a code matching "
                              "the filename")
            elif len(matches) > 1:
                codes = ", ".join(sorted(product_code(p) for p in matches))
                plan.status = STATUS_IMG_AMBIGUOUS
                plan.notes = f"Filename matches multiple product codes: {codes}"
                plan.error = "Filename matches more than one product code"
            else:
                plan.product = matches[0]
                plan.product_code = product_code(matches[0])
                plan.status = STATUS_IMG_PENDING
                plan.include = True
                plan.notes = f"Matches product '{plan.product_name}'"

        plans.append(plan)
        on_progress({
            "phase": "scan", "index": i, "total": total,
            "name": plan.filename, "status": plan.status, "message": plan.notes,
        })

    _flag_duplicate_sequences(plans)
    return plans


def _flag_duplicate_sequences(plans):
    """Note when two matched images claim the same order slot for one product."""
    by_product = {}
    for plan in plans:
        if plan.product is not None and plan.status == STATUS_IMG_PENDING:
            by_product.setdefault(_product_key(plan.product), []).append(plan)
    for group in by_product.values():
        seen = {}
        for plan in group:
            key = sequence_sort_key(plan.sequence)
            seen.setdefault(key, []).append(plan)
        for dupes in seen.values():
            if len(dupes) > 1:
                for plan in dupes:
                    plan.notes += "; duplicate image order for this product"


LIMIT_NOT_SENT_NOTE = ("not uploaded: the API key reached its daily call "
                       "limit - it stays in the folder for the next run")
LIMIT_NOT_ATTACHED_NOTE = ("uploaded, but the API key reached its daily call "
                           "limit before it could be attached - it will be "
                           "sent again next run")


class _KeyGate:
    """Holds every upload worker while the front-end gets another API key.

    The daily call quota belongs to the key, so when it runs out every worker
    hits it at about the same moment. The first to report it asks (once) for
    a new key; the rest wait here too, and all retry the request that hit the
    limit once a key is in. `key` counts the keys used: a worker whose request
    went out under a key already replaced just retries, rather than asking a
    second time.
    """

    def __init__(self, halted):
        self._cond = threading.Condition()
        self._halted = halted
        self.key = 0
        self.asking = False
        self.gave_up = False
        self.requests = queue.Queue()       # watched by the calling thread

    def ticket(self):
        with self._cond:
            return self.key

    def hold(self):
        """Wait out a key request in progress. False once it was refused."""
        with self._cond:
            while self.asking and not self.gave_up and not self._halted():
                self._cond.wait(0.1)
            return not self.gave_up

    def spent(self, ticket):
        """A request sent under key `ticket` hit the limit. True: retry it."""
        with self._cond:
            if self.gave_up:
                return False
            if self.key != ticket:
                return True                 # already replaced meanwhile
            if not self.asking:
                self.asking = True
                self.requests.put(ticket)
            while self.key == ticket and not self.gave_up:
                if self._halted():
                    return False
                self._cond.wait(0.1)
            return not self.gave_up

    def renewed(self):
        with self._cond:
            self.key += 1
            self.asking = False
            self._cond.notify_all()

    def give_up(self):
        with self._cond:
            self.gave_up = True
            self.asking = False
            self._cond.notify_all()


def upload_images(client, plans, replace_existing=False, move_processed=False,
                  on_progress=_noop, should_cancel=_never_cancel,
                  workers=IMAGE_UPLOAD_WORKERS,
                  shrink_over=IMAGE_SHRINK_OVER_BYTES, renew_key=None):
    """Upload approved images and attach them to their products.

    Images are grouped by product and uploaded in sequence order. By default a
    product's newly uploaded GUIDs are merged with its existing `files` in one
    PATCH, so nothing already attached is lost. When replace_existing is True,
    the product's files list is set to ONLY this run's uploads - any images it
    already had are dropped (detached). Returns report rows for every plan
    (skips and failures included).

    Up to `workers` products upload at the same time. Products are
    independent (each has its own transaction id and its own PATCH), and one
    at a time a run spent most of its life waiting on the network. Within a
    product, images still go up in sequence order and are attached together.
    on_progress is only ever called on the calling thread, as before;
    should_cancel is also called from the worker threads, so it must be
    thread-safe (threading.Event.is_set is). On cancel, no new image starts;
    a product that already uploaded some images still gets its PATCH, so those
    are attached rather than left to expire.

    Photos over `shrink_over` bytes are shrunk before upload (see
    image_shrink); the files in the folder are never changed. Pass 0 or None
    to send every file as it is.

    When move_processed is True, every image the run reached a verdict on is
    then filed into a Successful/ or Failed/ subfolder - see
    file_processed_images. A cancelled run files nothing: cancel means stop
    touching things, and the half-finished folder a partial filing would leave
    is harder to reason about than one nobody moved.

    When the API key's daily call limit runs out (client.QUOTA_EXHAUSTED),
    every worker pauses and `renew_key()` is called - on the calling thread,
    once - so the front-end can ask for another key and put it into the
    client (client.set_api_key). It returns True to carry on, and the
    requests that hit the limit are sent again; it is asked again if the new
    key runs out too. False, or no renew_key, stops the run: the images not
    yet done stay pending with `held_by_limit` set - not failed, so they stay
    in the folder for the next run - and the images already done are filed as
    usual.
    """
    to_upload = [p for p in plans if p.include and p.writable]

    # Group by product, preserving first-seen product order, and sort each
    # product's images by their sequence marker.
    groups = {}
    for plan in to_upload:
        groups.setdefault(_product_key(plan.product), []).append(plan)
    for group in groups.values():
        group.sort(key=lambda p: sequence_sort_key(p.sequence))

    total = len(to_upload)
    stop = threading.Event()

    def cancelled():
        if not stop.is_set() and should_cancel():
            stop.set()
        return stop.is_set()

    keys = _KeyGate(cancelled)

    def answer_key_request():
        """Ask the front-end for a new key if a worker hit the limit."""
        if keys.requests.empty():
            return
        while not keys.requests.empty():
            keys.requests.get_nowait()
        renewed = False
        if renew_key is not None and not cancelled():
            renewed = bool(renew_key())
        if renewed and not cancelled():
            keys.renewed()
        else:
            keys.give_up()

    # Workers post their per-image events here; this thread numbers them and
    # hands them to on_progress, so a front-end never hears from a worker.
    events = queue.Queue()
    done = 0

    def deliver():
        nonlocal done
        while True:
            try:
                event = events.get_nowait()
            except queue.Empty:
                return
            done += 1
            on_progress(dict(event, index=done, total=total))

    pending = deque(groups.values())
    workers = max(1, int(workers or 1))
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="image-upload") as pool:
        running = set()
        try:
            while pending or running:
                while (pending and len(running) < workers
                       and not cancelled() and not keys.gave_up):
                    running.add(pool.submit(
                        _upload_product, client, pending.popleft(),
                        replace_existing, shrink_over, cancelled, events.put,
                        keys))
                if not running:
                    break               # cancelled or out of calls; all idle
                finished, running = wait(running, timeout=0.1,
                                         return_when=FIRST_COMPLETED)
                deliver()
                answer_key_request()
                for future in finished:
                    future.result()             # re-raise a worker's crash
        except BaseException:
            stop.set()                          # let the others wind down
            keys.give_up()
            raise
    deliver()

    if keys.gave_up:
        for plan in to_upload:
            if plan.status == STATUS_IMG_PENDING and not plan.held_by_limit:
                plan.held_by_limit = True
                plan.notes = _append_note(plan.notes, LIMIT_NOT_SENT_NOTE)

    if move_processed and not cancelled():
        file_processed_images(plans, on_progress=on_progress)

    return [p.to_report_row() for p in plans]


def _upload_product(client, group, replace_existing, shrink_over, cancelled,
                    emit, keys=None):
    """Upload one product's images in order, then attach them. Worker thread.

    Touches only this group's plans, so workers never share a plan.
    """
    if keys is None:                    # nobody to ask: stop at the limit
        keys = _KeyGate(cancelled)
        keys.give_up()
    product = group[0].product
    existing = _dedupe(list(product.get("files") or []))
    uploaded = []  # plans whose image uploaded this round
    # Uploads and the patch that links them must share this.
    transaction_id = new_transaction_id()
    for plan in group:
        if cancelled() or not keys.hold():
            break
        guid, error = _upload_one(client, plan, transaction_id,
                                  shrink_over=shrink_over,
                                  should_cancel=cancelled, keys=keys)
        if error == CANCELLED:
            break               # cancelled while waiting out a 429: not sent
        if error == QUOTA_EXHAUSTED:
            break               # no new key: left pending, flagged by caller
        if guid:
            plan.file_guid = guid
            uploaded.append(plan)
        else:
            plan.status = STATUS_IMG_UPLOAD_FAILED
            plan.notes = _append_note(plan.notes, error)
            plan.error = f"upload rejected - {stable_cause(error)}"
        emit({"phase": "upload", "name": plan.filename,
              "status": plan.status, "message": plan.notes})

    if not uploaded:
        return
    new_guids = [p.file_guid for p in uploaded]
    if replace_existing:
        desired = _dedupe(new_guids)
        dropped = [g for g in existing if g not in desired]
    else:
        desired = _dedupe(existing + new_guids)
        dropped = []
    while True:
        ticket = keys.ticket()
        ok, error = client.attach_files(product_code(product), desired,
                                        product_id=product.get("id"),
                                        transaction_id=transaction_id)
        if ok or error != QUOTA_EXHAUSTED or not keys.spent(ticket):
            break
    if not ok and error == QUOTA_EXHAUSTED:
        # Not this image's fault, and the files expire unattached in about
        # 15 minutes - so pending again, to be sent next run.
        for plan in uploaded:
            plan.file_guid = ""
            plan.held_by_limit = True
            plan.notes = _append_note(plan.notes, LIMIT_NOT_ATTACHED_NOTE)
        return
    # Probed once per product, not once per image.
    attach_cause = None
    for plan in uploaded:
        if ok:
            plan.status = STATUS_IMG_UPLOADED
            if dropped:
                plan.notes = _append_note(
                    plan.notes,
                    f"replaced {len(dropped)} existing image(s)")
        else:
            if attach_cause is None:
                attach_cause = _attach_failure_cause(client, error,
                                                     new_guids)
            plan.status = STATUS_IMG_UPLOAD_FAILED
            plan.notes = _append_note(plan.notes,
                                      f"uploaded but not attached: {error}")
            plan.error = attach_cause


def _upload_one(client, plan, transaction_id=None,
                shrink_over=IMAGE_SHRINK_OVER_BYTES, should_cancel=None,
                keys=None):
    """Read, shrink if large, base64-encode and POST one image.

    Returns (guid, error). transaction_id ties the upload to the patch that
    will attach it; without it the returned guid never resolves. The hash is
    of the bytes actually sent, so a shrunk photo hashes as itself. If the
    key runs out of calls, `keys` waits for a new one and the POST is sent
    again (the file is read and shrunk only once).
    """
    try:
        with open(plan.path, "rb") as f:
            raw = f.read()
    except OSError as exc:
        return None, f"Could not read file: {exc}"
    data, note = shrink_image(raw, limit=shrink_over)
    plan.original_bytes, plan.uploaded_bytes = len(raw), len(data)
    if note:
        plan.notes = _append_note(plan.notes, note)
    content, digest = base64.b64encode(data).decode("ascii"), \
        content_hash_b64(data)
    while True:
        ticket = keys.ticket() if keys is not None else None
        guid, error = client.upload_file(plan.filename, content,
                                         content_hash=digest,
                                         transaction_id=transaction_id,
                                         should_cancel=should_cancel)
        if (error == QUOTA_EXHAUSTED and keys is not None
                and keys.spent(ticket)):
            continue
        return guid, error


def limit_summary(plans):
    """One line on images held back by the daily call limit, or "" if none."""
    held = sum(1 for p in plans if p.held_by_limit)
    if not held:
        return ""
    return (f"{held} image(s) not uploaded: the API key reached its daily "
            f"call limit. They are still in the folder - upload again with "
            f"another API key, or tomorrow.")


def shrink_summary(plans):
    """One line on the photos shrunk before upload, or "" if none were."""
    shrunk = [p for p in plans
              if p.uploaded_bytes and p.uploaded_bytes < p.original_bytes]
    if not shrunk:
        return ""
    before = sum(p.original_bytes for p in shrunk)
    after = sum(p.uploaded_bytes for p in shrunk)
    return (f"Shrank {len(shrunk)} photo(s) over "
            f"{format_size(IMAGE_SHRINK_OVER_BYTES)} before uploading: "
            f"{format_size(before)} became {format_size(after)}. "
            f"The files in the folder are unchanged.")


# Anything the API quoted back at us - a file guid, a code - is per-item, so it
# must not reach a grouping key.
_QUOTED = re.compile(r"'[^']*'")
# Skynamo prefixes each validation message with a code: "F002: ...", "P023: ...".
_API_CODE = re.compile(r'([A-Z]\d{3}:[^"\\\]]*)')


def stable_cause(text, limit=200):
    """An API error with the per-item values stripped out, so it groups.

    A body repeats one message per offending item and quotes each item's id, so
    grouping on it verbatim gives every product its own "cause" - a live run
    reported 51 failures as 17 different problems. The coded messages are
    extracted, de-duplicated and unquoted; failing that, quoted values are
    blanked and the text truncated.
    """
    text = text or ""
    codes = _API_CODE.findall(text)
    if codes:
        unique = sorted({_QUOTED.sub("'..'", c).strip().rstrip(".").strip()
                         for c in codes})
        return "; ".join(unique)[:limit]
    return _QUOTED.sub("'..'", text)[:limit]


def _attach_failure_cause(client, error, guids):
    """Why an attach failed, as a cause that groups, having checked the file.

    "File guid not found" means either that the upload did not really store the
    file or that the patch will not take a guid that does exist. These need
    opposite fixes, so one GET settles it - only ever after a failure, so a
    healthy run costs nothing.
    """
    cause = f"uploaded but not attached - {stable_cause(error)}"
    if not guids:
        return cause
    try:
        file_obj, get_error = client.get_file(guids[0])
    except Exception:       # a probe must never turn a failure into a crash
        return cause
    if file_obj is None:
        # The status is generic, so it can live in the grouped cause - and 404
        # (never stored) means something quite different from 403 or 500.
        return (cause + f" [and the uploaded file cannot be read back either"
                        f" ({stable_cause(get_error, limit=60)}), so the"
                        f" upload did not store it]")
    return (cause + " [but the uploaded file does exist, so the patch is "
                    "rejecting a valid file guid]")


# ---------------------------------------------------------------------------
# Filing processed images into Successful/ and Failed/
# ---------------------------------------------------------------------------

def filing_summary(plans):
    """{subfolder: count} of the images that were filed away."""
    counts = {}
    for plan in plans:
        if plan.moved_to:
            subfolder = plan.moved_to.split(os.sep)[0]
            counts[subfolder] = counts.get(subfolder, 0) + 1
    return counts


def filing_failures(plans):
    """Plans whose file could not be moved. Empty unless filing was attempted.

    Keyed on an error the mover actually recorded, not on an absent moved_to -
    a plan that was never filed (the option was off) is not a failure.
    """
    return [p for p in plans if p.filing_error]


def file_processed_images(plans, on_progress=_noop):
    """Move each processed image into a subfolder of the folder it came from.

    IMAGE_FOLDER_BY_STATUS decides where each one goes: an uploaded image is
    filed as successful, and everything the run could not upload - a failed
    upload, no matching product, an ambiguous code, an unsupported format - as
    failed. An image still marked STATUS_IMG_PENDING was deselected or never
    reached, so it is left alone and the folder goes on showing exactly what is
    outstanding.

    Each plan's `path` is updated to where its file now lives and `moved_to`
    records the destination relative to the image folder. Already-filed plans
    are skipped, so running this twice cannot nest the subfolders. A move that
    fails is recorded in the plan's notes and `filing_error` and never raises:
    the upload has already happened, and losing the run's report over one locked
    file would be the worse outcome. Not cancellable - it is local, fast, and
    stopping half way through would leave the folder in a state no report
    describes.

    Returns filing_summary(plans).
    """
    # `not plan.moved_to` keeps this idempotent: uploading the same plans twice
    # is allowed (an uploaded plan is still writable), and without the guard the
    # second pass would move Successful/ABC.png into Successful/Successful/.
    targets = [p for p in plans
               if p.status in IMAGE_FOLDER_BY_STATUS and not plan_filed(p)]
    total = len(targets)
    for i, plan in enumerate(targets, 1):
        subfolder = IMAGE_FOLDER_BY_STATUS[plan.status]
        error = _move_one(plan, subfolder)
        if error:
            plan.notes = _append_note(plan.notes, error)
        on_progress({
            "phase": "filing", "index": i, "total": total,
            "name": plan.filename, "status": plan.status,
            "message": error or f"moved to {plan.moved_to}",
        })
    return filing_summary(plans)


def plan_filed(plan):
    """True once this plan's file has been moved into a subfolder."""
    return bool(plan.moved_to)


def _move_one(plan, subfolder):
    """Move one image into `subfolder` of its own folder. Returns an error, "" if ok."""
    source = plan.path
    if not os.path.isfile(source):
        error = f"could not file the image: {source} is no longer there"
    else:
        destination_dir = os.path.join(os.path.dirname(source), subfolder)
        try:
            os.makedirs(destination_dir, exist_ok=True)
            # Pick the name first so an earlier run's image is never overwritten.
            destination = unique_destination(destination_dir, plan.filename)
            shutil.move(source, destination)
        # shutil.Error subclasses OSError, so a move failure lands here too.
        except OSError as exc:
            error = f"could not file the image into {subfolder}: {exc}"
        else:
            plan.path = destination
            plan.moved_to = os.path.join(subfolder,
                                         os.path.basename(destination))
            plan.filing_error = ""
            return ""
    plan.filing_error = error
    return error


def failure_reasons(plans, statuses=IMAGE_FAILURE_STATUSES):
    """Group failed plans by cause. Returns [(reason, count, example), ...].

    Sorted commonest first, and grouped on `plan.error` - the cause with the
    per-image specifics stripped out - so a run that fails for one reason
    collapses to a single entry instead of a thousand near-identical lines
    nobody reads. `notes` is the fallback for a plan that predates an error
    being recorded.
    """
    groups = {}
    for plan in plans:
        if plan.status not in statuses:
            continue
        reason = (plan.error or plan.notes
                  or f"({plan.status}, no reason recorded)")
        count, example = groups.get(reason, (0, plan.filename))
        groups[reason] = (count + 1, example)
    return sorted(((reason, count, example)
                   for reason, (count, example) in groups.items()),
                  key=lambda row: (-row[1], row[0]))


def write_report(report_rows, path, fieldnames=IMAGE_REPORT_FIELDNAMES):
    """Write report rows to a CSV at path (defaults to the upload columns)."""
    return reports.write_report(report_rows, path, fieldnames)


# ---------------------------------------------------------------------------
# Managing images already attached to a product
# ---------------------------------------------------------------------------

class AttachedImage:
    """One file currently attached to a product, and whether to remove it."""

    def __init__(self, product, guid):
        self.product = product
        self.guid = guid
        self.filename = ""          # resolved from GET /files/{guid}
        self.status = ""            # a STATUS_ATT_* value
        self.notes = ""
        self.delete = False         # ticked = detach from the product

    @property
    def product_code(self):
        return product_code(self.product)

    @property
    def product_name(self):
        return (self.product or {}).get("name", "")

    def to_report_row(self):
        return {
            "product_code": self.product_code,
            "matched_product": self.product_name,
            "filename": self.filename,
            "file_guid": self.guid,
            "status": self.status,
            "notes": self.notes,
        }


def list_attached_images(client, product, on_progress=_noop,
                         should_cancel=_never_cancel):
    """Resolve a product's attached file GUIDs to names. Performs NO writes."""
    guids = _dedupe(list(product.get("files") or []))
    total = len(guids)
    images = []
    for i, guid in enumerate(guids, 1):
        if should_cancel():
            break
        img = AttachedImage(product, guid)
        file_obj, error = client.get_file(guid)
        if file_obj is None:
            img.status = STATUS_ATT_FETCH_FAILED
            img.filename = "(unknown)"
            img.notes = error
        else:
            img.filename = file_obj.get("filename") or "(unnamed)"
            img.status = STATUS_ATT_LOADED
        images.append(img)
        on_progress({
            "phase": "list", "index": i, "total": total,
            "name": img.filename, "status": img.status, "message": img.notes,
        })
    return images


def delete_selected_images(client, product, images, on_progress=_noop,
                           should_cancel=_never_cancel):
    """Detach the images marked for deletion from the product (one PATCH).

    Skynamo has no delete endpoint, so removal means re-setting the product's
    files list to only the GUIDs the user kept. Returns report rows for every
    image (kept ones included). If nothing is marked, no request is made.
    """
    to_delete = [img for img in images if img.delete]
    if not to_delete or should_cancel():
        return [img.to_report_row() for img in images]

    keep = _dedupe([img.guid for img in images if not img.delete])
    ok, error = client.attach_files(product_code(product), keep,
                                    product_id=(product or {}).get("id"))
    total = len(to_delete)
    for i, img in enumerate(to_delete, 1):
        if ok:
            img.status = STATUS_ATT_DELETED
            img.notes = _append_note(img.notes, "detached from product")
        else:
            img.status = STATUS_ATT_DELETE_FAILED
            img.notes = _append_note(img.notes, error)
        on_progress({
            "phase": "delete", "index": i, "total": total,
            "name": img.filename, "status": img.status, "message": img.notes,
        })
    return [img.to_report_row() for img in images]
