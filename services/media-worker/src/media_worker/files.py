"""What is really inside an uploaded file.

Whatever the browser said is only a claim. Images are drawn again from their pixels,
so nothing hidden in the original, such as where a photo was taken, is ever public.
"""

import contextlib
import io
from dataclasses import dataclass

from PIL import Image, ImageCms, ImageOps

MOST_BYTES = 10 * 1024 * 1024  # the same limits as in contracts/openapi
MOST_PDF_BYTES = 20 * 1024 * 1024
# A small file can describe a gigantic picture that fills all memory.
MOST_PIXELS = 50_000_000
AVATAR_WIDTHS = [64, 256, 512]
POST_WIDTHS = [320, 640, 1280, 2048]
TYPES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}


class Invalid(Exception):
    """Damaged, too large, or not what it claims to be."""


@dataclass(frozen=True, slots=True)
class Size:
    width: int
    height: int
    webp: bytes


@dataclass(frozen=True, slots=True)
class Checked:
    # Smallest first.
    sizes: list[Size]
    # A small copy for the content check.
    preview: bytes


def check_image(data: bytes, declared_type: str, *, avatar: bool) -> Checked:
    """Slow, so run it in a thread."""
    if not data or len(data) > MOST_BYTES or declared_type not in TYPES:
        raise Invalid
    try:
        with Image.open(io.BytesIO(data), formats=[TYPES[declared_type]]) as image:
            if image.width * image.height > MOST_PIXELS:
                raise Invalid
            # JPEG can be opened at a smaller size, which saves most of the memory.
            image.draft("RGB", (POST_WIDTHS[-1], POST_WIDTHS[-1]))
            image.load()
            picture = _plain(image)
    except Invalid:
        raise
    except Exception as error:
        # A damaged file can fail anywhere inside Pillow, in many ways.
        raise Invalid from error
    if avatar:
        side = min(picture.size)
        square = ImageOps.fit(picture, (side, side))
        sizes = [_resized(square, width) for width in AVATAR_WIDTHS]
    else:
        largest = min(picture.width, POST_WIDTHS[-1])
        widths = [width for width in POST_WIDTHS if width < largest]
        sizes = [_resized(picture, width) for width in [*widths, largest]]
    preview = picture.copy()
    preview.thumbnail((1024, 1024))
    return Checked(sizes, _saved(preview, "JPEG", quality=85))


def _plain(image: Image.Image) -> Image.Image:
    """Upright, in ordinary colours, on white where it was see-through."""
    profile = image.info.get("icc_profile")
    upright = ImageOps.exif_transpose(image)
    if profile and upright.mode == "RGB":
        # Phones use wider colours. Without this they would look dull. A broken
        # colour profile is no reason to refuse a photo.
        with contextlib.suppress(ImageCms.PyCMSError, OSError):
            upright = (
                ImageCms.profileToProfile(
                    upright,
                    ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                    ImageCms.createProfile("sRGB"),
                )
                or upright
            )
    if upright.mode in {"RGBA", "LA", "PA"} or "transparency" in upright.info:
        layer = upright.convert("RGBA")
        upright = Image.new("RGB", layer.size, "white")
        upright.paste(layer, mask=layer.getchannel("A"))
    # A new picture made only of pixels: nothing else can come along.
    clean = Image.new("RGB", upright.size)
    clean.paste(upright.convert("RGB"))
    return clean


def _resized(picture: Image.Image, width: int) -> Size:
    height = max(1, round(picture.height * width / picture.width))
    small = picture.resize((width, height), Image.Resampling.LANCZOS)
    return Size(width, height, _saved(small, "WEBP", quality=80))


def _saved(picture: Image.Image, kind: str, *, quality: int) -> bytes:
    out = io.BytesIO()
    picture.save(out, kind, quality=quality)
    return out.getvalue()


def check_pdf(data: bytes) -> None:
    """That it is a whole PDF. It is only ever downloaded, never opened here."""
    whole = data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]
    if not whole or len(data) > MOST_PDF_BYTES:
        raise Invalid
