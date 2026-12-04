"""图像输入解析工具。"""

from __future__ import annotations

import base64
import binascii
import io

from PIL import Image


class ImageDecodeError(ValueError):
    pass


def b64_to_pil(image_b64: str) -> Image.Image:
    """把 base64 或 data URL 解码为 PIL 图像。"""
    if not image_b64:
        raise ImageDecodeError("empty image data")
    data = image_b64.strip()
    if data.startswith("data:"):
        # data:image/jpeg;base64,xxxx
        try:
            data = data.split(",", 1)[1]
        except IndexError as exc:
            raise ImageDecodeError("malformed data URL") from exc
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageDecodeError("invalid base64") from exc
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
        return img.convert("RGB")
    except Exception as exc:  # noqa: BLE001
        raise ImageDecodeError(f"cannot decode image: {exc}") from exc
