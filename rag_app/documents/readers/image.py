"""Keep bounded static images as review originals, not retrieval text."""
from io import BytesIO

from PIL import Image

from .document import Document, Gap


def parse(raw: bytes, *, expected_format: str) -> Document:
    try:
        with Image.open(BytesIO(raw), formats=("JPEG", "PNG")) as image:
            if image.format.lower() != expected_format:
                raise ValueError("图片内容与扩展名不符。")
            width, height = image.size
            if width * height > 32_000_000 or getattr(image, "n_frames", 1) != 1:
                raise ValueError("仅支持不超过 3200 万像素的单帧图片。")
            image.load()
            if image.getexif().get(274) in (5, 6, 7, 8):
                width, height = height, width
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取图片。") from exc
    return Document(1, [], [Gap("needs_ocr", {
        "kind": "image", "unit": 1, "label": "原图",
        "width": width, "height": height, "box": [0.0, 0.0, 1.0, 1.0],
    })])
