"""只处理模型副本。先规划所有图片，再逐张解码，避免同时保留多张原始像素图。"""

from __future__ import annotations

import base64
import math
from dataclasses import dataclass, replace
from io import BytesIO
from typing import Literal

from muad_common.model_images import ImagePolicy
from PIL import Image, ImageOps

from .provider import ImagePart


class ImageError(Exception):
    def __init__(self, code: Literal["MODEL_IMAGE_LIMIT", "MODEL_IMAGE_INVALID", "MODEL_IMAGE_UNSUPPORTED"]):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Source:
    part: ImagePart
    width: int
    height: int
    mime: str
    size: int
    animated: bool

    @property
    def length(self) -> int:
        return max(self.width, self.height)

    def wanted(self, policy: ImagePolicy) -> int:
        if self.length <= policy.long_side or self.length < policy.long_ratio * min(self.width, self.height):
            return 1
        count = math.ceil((self.length - policy.overlap) / (policy.tile_side - policy.overlap))
        return min(policy.max_tiles, max(2, count))


def inspect_image(part: ImagePart, policy: ImagePolicy) -> Source:
    data = base64.b64decode(part.data_base64, validate=True)
    with Image.open(BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
        w, h = image.size
        if w * h > policy.max_pixels:
            raise ImageError("MODEL_IMAGE_LIMIT")
        # 分片配额只依赖长短边。PNG 的 getexif 可能触发完整解码，方向留到裁剪前处理。
        mime = Image.MIME[image.format or ""]
        animated = getattr(image, "is_animated", False)
        # 变换时会再次打开并解码源图，预检阶段无需重复解码。
        if max(w, h) <= policy.max_side and len(data) <= policy.max_bytes:
            image.load()
        return Source(part, w, h, mime, len(data), animated)


def allocate(sources: list[Source], policy: ImagePolicy) -> list[int]:
    if len(sources) > policy.max_blocks:
        raise ImageError("MODEL_IMAGE_LIMIT")
    counts = [1] * len(sources)
    wanted = [s.wanted(policy) for s in sources]
    for _ in range(min(sum(wanted), policy.max_blocks) - len(sources)):
        candidates = (i for i, n in enumerate(counts) if n < wanted[i])
        index = max(candidates, key=lambda i: (sources[i].length - policy.overlap) / counts[i])
        counts[index] += 1
    return counts


def regions(source: Source, count: int, overlap: int) -> list[tuple[int, int, int, int]]:
    w, h = source.width, source.height
    if count == 1:
        return [(0, 0, w, h)]
    steps = [i * (source.length - overlap) // count for i in range(count + 1)]
    return [
        (0, start, w, end + overlap) if h >= w else (start, 0, end + overlap, h)
        for start, end in zip(steps[:-1], steps[1:], strict=True)
    ]


def _encode(image: Image.Image, jpeg: bool, policy: ImagePolicy, limit: int) -> bytes:
    best = b""
    for quality in policy.jpeg_quality if jpeg else (0,):
        with BytesIO() as output:
            if jpeg:
                image.convert("RGB").save(output, "JPEG", quality=quality, subsampling=0)
            else:
                image.save(output, "PNG", compress_level=6)
            data = output.getvalue()
        if len(data) <= limit:
            return data
        if not best or len(data) < len(best):
            best = data
    return best


def _fit(image: Image.Image, jpeg: bool, tiled: bool, policy: ImagePolicy, limit: int) -> bytes:
    w, h = image.size
    scale = min(1.0, policy.max_side / max(w, h))
    if tiled:
        scale = min(scale, math.sqrt(policy.tile_pixels / (w * h)))
    for _ in range(policy.shrink_rounds + 1):
        size = (max(1, math.floor(w * scale + 1e-9)), max(1, math.floor(h * scale + 1e-9)))
        resized = image if size == image.size else image.resize(size, Image.Resampling.LANCZOS)
        data = _encode(resized, jpeg, policy, limit)
        if len(data) <= limit:
            return data
        scale *= policy.shrink_factor
    raise ImageError("MODEL_IMAGE_LIMIT")


def render(source: Source, count: int, policy: ImagePolicy, limit: int) -> list[ImagePart]:
    if count == 1 and source.length <= policy.max_side and source.size <= limit:
        return [ImagePart(source.mime, source.part.data_base64, source.part.artifact_id)]
    if source.animated:
        raise ImageError("MODEL_IMAGE_UNSUPPORTED")
    jpeg = source.mime == "image/jpeg"
    result: list[ImagePart] = []
    with Image.open(BytesIO(base64.b64decode(source.part.data_base64, validate=True))) as original:
        ImageOps.exif_transpose(original, in_place=True)
        oriented = replace(source, width=original.width, height=original.height)
        for box in regions(oriented, count, policy.overlap):
            with original.crop(box) as crop:
                if not jpeg and crop.mode not in ("RGB", "RGBA", "L", "LA"):
                    crop = crop.convert("RGBA")
                data = _fit(crop, jpeg, count > 1, policy, limit)
            result.append(
                ImagePart(
                    "image/jpeg" if jpeg else "image/png",
                    base64.b64encode(data).decode("ascii"),
                    source.part.artifact_id,
                )
            )
    return result


def checked_source(part: ImagePart, policy: ImagePolicy) -> Source:
    try:
        return inspect_image(part, policy)
    except Image.DecompressionBombError as exc:
        raise ImageError("MODEL_IMAGE_LIMIT") from exc
    except (OSError, ValueError, SyntaxError, OverflowError) as exc:
        raise ImageError("MODEL_IMAGE_INVALID") from exc
