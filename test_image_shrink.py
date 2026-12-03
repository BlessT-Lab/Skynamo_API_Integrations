"""Offline tests for shrinking large photos before upload (image_shrink.py).

Images are generated in memory with Pillow - no files, no network.
"""

import io
import random
import sys

from PIL import Image

from skynamo_geo.config import (
    IMAGE_SHRINK_MAX_EDGE, IMAGE_SHRINK_MIN_EDGE, IMAGE_SHRINK_OVER_BYTES,
)
from skynamo_geo.image_shrink import format_size, shrink_image

LIMIT = IMAGE_SHRINK_OVER_BYTES
rng = random.Random(7)


def noise(w, h, mode="RGB"):
    """Random pixels: the worst case for compression, so files come out big."""
    bands = len(mode)
    return Image.frombytes(mode, (w, h), rng.randbytes(w * h * bands))


def photo_like(w, h):
    """Smooth gradients plus mild grain - compresses like a real photo."""
    grad = Image.linear_gradient("L").resize((w, h))
    grain = Image.effect_noise((w, h), 40)
    return Image.merge("RGB", (grad, grain, grad.transpose(Image.FLIP_LEFT_RIGHT)))


def encode(image, fmt, **kw):
    buf = io.BytesIO()
    image.save(buf, fmt, **kw)
    return buf.getvalue()


def opened(data):
    return Image.open(io.BytesIO(data))


# --- sizes are shown the way Explorer shows them ---------------------------
assert format_size(IMAGE_SHRINK_OVER_BYTES) == "1.5 MB"
assert format_size(4_404_019) == "4.2 MB"
assert format_size(624_640) == "610 KB"
assert format_size(10) == "1 KB"

# --- at or under the limit: untouched, no note -----------------------------
small = encode(photo_like(800, 600), "JPEG", quality=90)
assert len(small) <= LIMIT
assert shrink_image(small) == (small, "")
assert shrink_image(small * 1000, limit=0) == (small * 1000, ""), "0 = off"
assert shrink_image(small * 1000, limit=None) == (small * 1000, ""), "None = off"

# --- a big phone-style JPEG comes back a JPEG, under the limit -------------
big = encode(photo_like(4000, 3000), "JPEG", quality=98)
assert len(big) > LIMIT, format_size(len(big))
out, note = shrink_image(big)
img = opened(out)
assert img.format == "JPEG", "the format is kept, so the filename stays true"
assert len(out) <= LIMIT, format_size(len(out))
assert max(img.size) == IMAGE_SHRINK_MAX_EDGE, img.size
assert img.size == (2048, 1536), "aspect ratio kept"
assert note.startswith(f"shrunk from {format_size(len(big))} to "), note
assert "2048x1536" in note and "still over" not in note, note

# --- incompressible content steps down further, but not past the floor -----
dense = encode(noise(3000, 2000), "JPEG", quality=98)
tight = 600 * 1024
out, note = shrink_image(dense, limit=tight)
img = opened(out)
assert len(out) < len(dense)
assert IMAGE_SHRINK_MIN_EDGE <= max(img.size) < IMAGE_SHRINK_MAX_EDGE, img.size
assert len(out) <= tight or max(img.size) == IMAGE_SHRINK_MIN_EDGE

# ...and when even the floor is over the limit, it says so (and still sends
# the smaller version - smaller is the point, the limit is only a trigger).
huge_png = encode(noise(3000, 2000), "PNG")
out, note = shrink_image(huge_png, limit=tight)
img = opened(out)
assert img.format == "PNG" and max(img.size) == IMAGE_SHRINK_MIN_EDGE, img.size
assert len(out) < len(huge_png) and len(out) > tight
assert note.endswith(f"still over {format_size(tight)}"), note

# --- never enlarged --------------------------------------------------------
# A file over the limit whose pixels are already small (here: noise, tiny
# limit) is re-encoded at its own size, never scaled up.
mid = encode(noise(600, 400), "JPEG", quality=95)
out, note = shrink_image(mid, limit=1000)
assert opened(out).size == (600, 400) or out is mid

# --- never swapped for something bigger -----------------------------------
# A heavily compressed JPEG re-encoded at quality 85 grows; send the original.
crushed = encode(noise(400, 300), "JPEG", quality=20)
out, note = shrink_image(crushed, limit=100, max_edge=4000, min_edge=4000)
assert out is crushed and note == \
    "not shrunk - re-encoding did not make it smaller", note

# --- the camera's rotation is applied; the metadata (GPS too) is not kept --
sideways = photo_like(4000, 3000)
exif = Image.Exif()
exif[0x0112] = 6            # Orientation: rotate 90 degrees to display
exif[0x8825] = {2: (33.0, 55.0, 0.0)}   # a GPS block
tagged = encode(sideways, "JPEG", quality=98, exif=exif)
assert len(tagged) > LIMIT
out, note = shrink_image(tagged)
img = opened(out)
assert img.size == (1536, 2048), "portrait, the way the phone showed it"
assert len(img.getexif()) == 0, "no orientation flag, no GPS"

# --- PNG transparency survives ---------------------------------------------
rgba = noise(2600, 1800, "RGBA")
out, _note = shrink_image(encode(rgba, "PNG"))
img = opened(out)
assert img.format == "PNG" and img.mode == "RGBA", img.mode

# a palette PNG with a transparent colour is widened, transparency kept
pal = noise(2600, 1800, "RGB").quantize(256)
pal.info["transparency"] = 0
pal_bytes = encode(pal, "PNG", transparency=0)
if len(pal_bytes) > LIMIT:
    out, _note = shrink_image(pal_bytes)
    assert opened(out).mode == "RGBA", opened(out).mode

# --- a colour profile is carried over --------------------------------------
from PIL import ImageCms  # noqa: E402
srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
profiled = encode(photo_like(4000, 3000), "JPEG", quality=98, icc_profile=srgb)
out, _note = shrink_image(profiled)
assert opened(out).info.get("icc_profile") == srgb

# --- it never fails an upload ----------------------------------------------
broken = b"\xff\xd8\xff\xe0" + rng.randbytes(LIMIT + 10)
out, note = shrink_image(broken)
assert out is broken and note.startswith("not shrunk - "), note
assert len(note) <= 200

gif = encode(noise(10, 10), "GIF") + b"\x00" * (LIMIT + 1)
out, note = shrink_image(gif)
assert out is gif and note == "not shrunk - unexpected format GIF", note

# Pillow missing (a build without it): the original goes up, with a reason.
saved = {k: v for k, v in sys.modules.items() if k == "PIL" or k.startswith("PIL.")}
try:
    sys.modules["PIL"] = None
    out, note = shrink_image(big)
    assert out is big and "image library is not available" in note, note
finally:
    del sys.modules["PIL"]
    sys.modules.update(saved)

print("All image shrink tests passed")
