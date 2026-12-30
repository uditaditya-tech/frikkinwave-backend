"""Real, broken and hostile files."""

import io
import struct
import zlib
from typing import Any

import pytest
from media_worker import files
from media_worker.files import Invalid, check_image, check_pdf
from PIL import Image, ImageCms

from tests.media.conftest import opened, picture

PLACE = "28.571 north, my home"


def test_sizes_are_made_but_never_enlarged() -> None:
    large = check_image(picture(size=(4000, 3000)), "image/jpeg", avatar=False)
    assert [(s.width, s.height) for s in large.sizes] == [
        (320, 240),
        (640, 480),
        (1280, 960),
        (2048, 1536),
    ]
    small = check_image(picture(size=(500, 100)), "image/jpeg", avatar=False)
    assert [(s.width, s.height) for s in small.sizes] == [(320, 64), (500, 100)]
    assert [opened(s.webp).size for s in small.sizes] == [(320, 64), (500, 100)]
    thin = check_image(picture(size=(3000, 2)), "image/jpeg", avatar=False)
    assert all(size.height >= 1 for size in thin.sizes)
    assert max(opened(large.preview).size) == 1024


def test_avatars_are_always_the_same_three_squares() -> None:
    for size in ((4000, 1000), (30, 90)):
        checked = check_image(picture(size=size), "image/jpeg", avatar=True)
        assert [(s.width, s.height) for s in checked.sizes] == [(64, 64), (256, 256), (512, 512)]


def test_where_a_photo_was_taken_is_gone() -> None:
    exif = Image.Exif()
    exif[0x010E] = PLACE  # description
    exif.get_ifd(0x8825)[2] = (28.0, 34.0, 16.0)  # GPS latitude
    originals: list[tuple[str, dict[str, Any]]] = [
        ("JPEG", {"comment": PLACE.encode()}),
        ("WEBP", {"xmp": PLACE.encode()}),
        ("PNG", {}),
    ]
    for kind, more in originals:
        original = picture(kind, exif=exif, **more)
        assert PLACE.encode() in original
        checked = check_image(original, f"image/{kind.lower()}", avatar=False)
        for data in [checked.preview, *(size.webp for size in checked.sizes)]:
            assert PLACE.encode() not in data
            assert not opened(data).getexif()
            assert not opened(data).info.keys() & {"exif", "xmp", "comment", "icc_profile"}


def test_a_photo_taken_sideways_is_shown_upright() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # turn by 90 degrees
    checked = check_image(picture(exif=exif), "image/jpeg", avatar=False)
    assert (checked.sizes[-1].width, checked.sizes[-1].height) == (500, 1000)
    top, bottom = (opened(checked.sizes[-1].webp).getpixel((250, y)) for y in (100, 900))
    assert top[0] > 200 > bottom[0]  # type: ignore[index]


@pytest.mark.parametrize("mode", ["L", "P", "1", "RGBA", "LA", "I;16"])
def test_unusual_colours_work(mode: str) -> None:
    assert check_image(picture("PNG", mode=mode), "image/png", avatar=True)


def test_other_colour_profiles() -> None:
    for profile in (ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes(), b"junk"):
        assert check_image(picture(icc_profile=profile), "image/jpeg", avatar=False)
    assert check_image(picture(mode="CMYK"), "image/jpeg", avatar=False)


def test_see_through_becomes_white() -> None:
    out = io.BytesIO()
    Image.new("RGBA", (400, 400), (0, 0, 0, 0)).save(out, "PNG")
    checked = check_image(out.getvalue(), "image/png", avatar=True)
    assert min(opened(checked.sizes[0].webp).getpixel((5, 5))) > 250  # type: ignore[arg-type]


def gigantic_png(side: int = 60_000) -> bytes:
    """Under 1 KB, but describes 3.6 billion pixels."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        )

    header = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    body = chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\0" * 100))
    return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")


@pytest.mark.parametrize(
    ("data", "declared"),
    [
        (b"", "image/jpeg"),
        (b"<svg onload='alert(1)'/>", "image/png"),
        (b"MZ\x90\x00 a program", "image/jpeg"),
        (picture("PNG"), "image/jpeg"),  # a real image, but not what was claimed
        (picture("GIF"), "image/gif"),
        (picture()[:4000], "image/jpeg"),  # cut off
        (gigantic_png(), "image/png"),
        (picture("PNG", size=(8000, 7000)), "image/png"),  # whole, but would need much memory
        (picture() + b"\0" * files.MOST_BYTES, "image/jpeg"),
    ],
)
def test_bad_files_are_refused(data: bytes, declared: str) -> None:
    with pytest.raises(Invalid):
        check_image(data, declared, avatar=False)


def test_pdfs() -> None:
    good = b"%PDF-1.7\n...\n%%EOF\n"
    check_pdf(good)
    for bad in (b"", b"<html>%PDF-", b"%PDF-1.7 cut off", good + b"\0" * files.MOST_PDF_BYTES):
        with pytest.raises(Invalid):
            check_pdf(bad)
