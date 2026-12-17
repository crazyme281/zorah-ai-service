"""PNG encode/decode with provenance metadata (design doc section 10: every
result carries model version and seed so it can be reproduced)."""
from __future__ import annotations

import io

import numpy as np
from PIL import Image, ImageOps, PngImagePlugin

# A decompression-bomb guard that is independent of Pillow's default warning.
MAX_DECODE_PIXELS = 12_000_000


class ImageDecodeError(ValueError):
    pass


def decode_image(data: bytes) -> np.ndarray:
    """Bytes (PNG/JPEG/WebP) -> (H, W, 3) uint8. Transparency is flattened onto white."""
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_DECODE_PIXELS:
            raise ImageDecodeError("image is too large to process")
        img = _exif_transpose(img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            img = Image.alpha_composite(bg, rgba)
        return np.asarray(img.convert("RGB"), dtype=np.uint8)
    except ImageDecodeError:
        raise
    except Exception as e:                      # corrupt / unsupported
        raise ImageDecodeError("that file couldn't be read as an image") from e


def _exif_transpose(img: Image.Image) -> Image.Image:
    try:
        return ImageOps.exif_transpose(img)
    except Exception:
        return img


def encode_png(arr: np.ndarray, metadata: dict | None = None) -> bytes:
    """(H, W, 3) uint8 -> PNG bytes with tEXt chunks for the metadata."""
    info = PngImagePlugin.PngInfo()
    for k, v in (metadata or {}).items():
        info.add_text(f"zorah:{k}", str(v)[:400])
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(arr)).save(buf, format="PNG", pnginfo=info, optimize=False,
                                                    compress_level=4)
    return buf.getvalue()


def encode_jpeg(arr: np.ndarray, quality: int = 92) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(arr)).save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def read_metadata(png: bytes) -> dict:
    img = Image.open(io.BytesIO(png))
    return {k[6:]: v for k, v in img.text.items() if k.startswith("zorah:")}


def resize(arr: np.ndarray, width: int, height: int) -> np.ndarray:
    return np.asarray(Image.fromarray(arr).resize((width, height), Image.LANCZOS), dtype=np.uint8)
