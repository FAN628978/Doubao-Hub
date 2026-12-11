import io

from fastapi import HTTPException
from PIL import Image

MAX_IMAGE = 15 * 1024 * 1024


def image_mime(data):
    if not data or len(data) > MAX_IMAGE:
        raise HTTPException(413, "单图须为 1B 至 15MB")
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in ("PNG", "JPEG", "WEBP") or min(image.size) < 128 or max(image.size) > 8192:
                raise ValueError()
            mime = Image.MIME[image.format]
            image.verify()
            return mime
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(422, "图片格式或尺寸无效")
