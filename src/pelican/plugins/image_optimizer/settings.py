"""Configuration shared by Pelican, the image encoder and the benchmarks."""

from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal, TypedDict

IMAGE_DIRECTORY: Final = "images"
ARTICLE_SELECTOR: Final = ".post-content img"
JPEG: Final = "JPEG"
PNG: Final = "PNG"
MPO: Final = "MPO"
EXTENSIONS: Final = frozenset({".jpg", ".jpeg", ".png"})


class Format(StrEnum):
    WEBP = "webp"
    AVIF = "avif"


FormatName = Format | Literal["webp", "avif"]
CachePath = str | Path | None


class ImageOverrides(TypedDict, total=False):
    """Settings that may vary by image path."""

    sizes: str
    lazy: bool
    decoding: bool
    dimensions: bool
    jpeg_quality: int
    max_size: int
    min_bytes: int
    png: bool
    jpeg: bool
    formats: Sequence[FormatName]
    widths: Sequence[int]
    webp_quality: int
    avif_quality: int
    cache_dir: CachePath


class OptimizerSettings(ImageOverrides, total=False):
    """Partial settings supplied in pelicanconf.py."""

    enabled: bool
    markup: bool
    selector: str
    workers: int
    exclude: Sequence[str]
    overrides: Mapping[str, ImageOverrides]
    stats: bool


class OptimizerConfig(TypedDict):
    enabled: bool
    markup: bool
    selector: str
    sizes: str
    lazy: bool
    decoding: bool
    dimensions: bool
    jpeg_quality: int
    max_size: int
    min_bytes: int
    png: bool
    jpeg: bool
    formats: Sequence[FormatName]
    widths: Sequence[int]
    webp_quality: int
    avif_quality: int
    workers: int
    cache_dir: CachePath
    exclude: Sequence[str]
    overrides: Mapping[str, ImageOverrides]
    stats: bool


DEFAULTS: Final[OptimizerConfig] = OptimizerConfig(
    enabled=False,
    markup=True,
    selector="article img",
    sizes="100vw",
    lazy=True,
    decoding=True,
    dimensions=True,
    jpeg_quality=85,
    max_size=1920,
    min_bytes=32768,
    png=True,
    jpeg=True,
    formats=(Format.WEBP,),
    widths=(640, 1280, 1920),
    webp_quality=82,
    avif_quality=65,
    workers=4,
    cache_dir=".cache/image-optimizer",
    exclude=(),
    overrides={},
    stats=True,
)
