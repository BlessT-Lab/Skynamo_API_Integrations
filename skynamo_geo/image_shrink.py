"""Shrink a large photo before it is uploaded.

Upload time is mostly the bytes: a phone photo is 3-8 MB and goes up
base64-encoded, a third bigger again, while a product image needs a few hundred
KB. So anything over IMAGE_SHRINK_OVER_BYTES is re-encoded smaller before
upload. Only the bytes sent change - the file in the folder is never touched.

The rules:
  * The format is kept (a .png stays a PNG, a .jpg a JPEG), so the filename
    sent to Skynamo still matches its content.
  * The longest side is brought down to IMAGE_SHRINK_MAX_EDGE; if that is still
    over the limit, it steps down further, never below IMAGE_SHRINK_MIN_EDGE.
  * Never enlarged, and never swapped for something bigger: if re-encoding does
    not make it smaller, the original goes up.
  * The camera's rotation flag is applied to the pixels first - the metadata is
    not carried over, and without this a portrait photo would arrive on its
    side. Dropping the metadata also drops a phone photo's GPS position.
  * It never fails an upload. Anything Pillow cannot handle (or Pillow missing)
    sends the original, with a note saying why.
"""

import io

from .config import (
    IMAGE_SHRINK_JPEG_QUALITY, IMAGE_SHRINK_MAX_EDGE, IMAGE_SHRINK_MIN_EDGE,
    IMAGE_SHRINK_OVER_BYTES,
)

_STEP = 0.8     # each further attempt is this much smaller on each side


def format_size(n):
    """Bytes as Windows Explorer would show them: '4.2 MB', '610 KB'."""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{max(1, round(n / 1024))} KB"


def shrink_image(data, limit=IMAGE_SHRINK_OVER_BYTES,
                 max_edge=IMAGE_SHRINK_MAX_EDGE, min_edge=IMAGE_SHRINK_MIN_EDGE):
    """Return (bytes_to_upload, note).

    `data` is the file's raw bytes. At or under `limit` it comes back unchanged
    with no note. Otherwise the smaller re-encoding comes back with a note
    saying what was done, or the original with a note saying why not.
    """
    if not limit or len(data) <= limit:
        return data, ""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return data, "not shrunk - the image library is not available"
    try:
        image = Image.open(io.BytesIO(data))
        fmt = image.format
        if fmt not in ("JPEG", "PNG"):
            return data, f"not shrunk - unexpected format {fmt}"
        icc = image.info.get("icc_profile")     # keep the colours right
        # Decode a big JPEG at reduced scale straight away (much faster);
        # draft never goes below the size asked for.
        image.draft(None, (max_edge, max_edge))
        image = ImageOps.exif_transpose(image)
        image = _encodable(image, fmt)

        edge = max_edge
        while True:
            attempt = image.copy()
            attempt.thumbnail((edge, edge), Image.LANCZOS)
            out = _encode(attempt, fmt, icc)
            if len(out) <= limit or edge <= min_edge:
                break
            edge = max(min_edge, int(edge * _STEP))
    except Exception as exc:  # corrupt, truncated, too many pixels, ...
        return data, f"not shrunk - {type(exc).__name__}: {exc}"[:200]

    if len(out) >= len(data):
        return data, "not shrunk - re-encoding did not make it smaller"
    note = (f"shrunk from {format_size(len(data))} to "
            f"{format_size(len(out))} ({attempt.width}x{attempt.height})")
    if len(out) > limit:
        note += f", still over {format_size(limit)}"
    return out, note


def _encodable(image, fmt):
    """The image in a mode its own format can save and resize cleanly."""
    if fmt == "JPEG":
        return image if image.mode in ("L", "RGB", "CMYK") else image.convert("RGB")
    if image.mode in ("L", "LA", "RGB", "RGBA"):
        return image
    # Palette and 1-bit images resize with nearest-neighbour only, and 16-bit
    # ones not at all, so widen them; keep transparency where there is any.
    has_alpha = image.mode in ("PA", "La") or "transparency" in image.info
    return image.convert("RGBA" if has_alpha else "RGB")


def _encode(image, fmt, icc):
    buf = io.BytesIO()
    extra = {"icc_profile": icc} if icc else {}
    if fmt == "JPEG":
        image.save(buf, "JPEG", quality=IMAGE_SHRINK_JPEG_QUALITY,
                   optimize=True, **extra)
    else:
        # zlib's default level: measured on a 2048 px photo, optimize=True was
        # 12x slower for a file only 2% smaller - not worth it per upload.
        image.save(buf, "PNG", compress_level=6, **extra)
    return buf.getvalue()
