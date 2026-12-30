import io

import pytest
from PIL import Image

from tests.service.conftest import anyio_backend, kafka

__all__ = ["anyio_backend", "kafka"]


def picture(
    kind: str = "JPEG", size: tuple[int, int] = (1000, 500), mode: str = "RGB", **more: object
) -> bytes:
    out = io.BytesIO()
    # Half red, half blue, so that turning it is visible.
    image = Image.new("RGB", size, "red")
    image.paste("blue", (size[0] // 2, 0, size[0], size[1]))
    image.convert(mode).save(out, kind, **more)
    return out.getvalue()


def opened(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


@pytest.fixture
def photo() -> bytes:
    return picture()
