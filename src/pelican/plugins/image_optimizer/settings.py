"""Configuration shared by Pelican, the image encoder and the benchmarks."""

from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal, NamedTuple, TypedDict

from bs4 import BeautifulSoup

IMAGE_DIRECTORY: Final = "images"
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


class OptimizerSettings(ImageOverrides, total=False):
    """Partial settings supplied in pelicanconf.py."""

    cache_dir: CachePath
    enabled: bool
    markup: bool
    selector: str
    workers: int
    exclude: Sequence[str]
    overrides: Mapping[str, ImageOverrides]
    stats: bool


class OptimizerConfig(TypedDict):
    """Complete settings after filling in the defaults."""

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


class Rule(NamedTuple):
    expected: str
    accepts: Callable[[object], bool]


def is_integer(value: object, low: int, high: int | None = None) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= low
        and (high is None or value <= high)
    )


def is_sequence_of(value: object, accepts: Callable[[object], bool]) -> bool:
    return (
        isinstance(value, Sequence)
        and not isinstance(value, str | bytes)
        and all(accepts(item) for item in value)
    )


def is_selector(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        BeautifulSoup("", "html.parser").select(value)
    except Exception:  # Whatever the selector engine raises, it cannot be used.
        return False
    return True


BOOLEAN: Final = Rule("True or False", lambda v: isinstance(v, bool))
POSITIVE: Final = Rule("an integer of at least 1", lambda v: is_integer(v, 1))
QUALITY: Final = Rule("an integer from 0 to 100", lambda v: is_integer(v, 0, 100))

RULES: Final[Mapping[str, Rule]] = {
    "enabled": BOOLEAN,
    "markup": BOOLEAN,
    "selector": Rule("a valid CSS selector", is_selector),
    "sizes": Rule("a string", lambda v: isinstance(v, str)),
    "lazy": BOOLEAN,
    "decoding": BOOLEAN,
    "dimensions": BOOLEAN,
    "jpeg_quality": QUALITY,
    "max_size": POSITIVE,
    "min_bytes": Rule("an integer of at least 0", lambda v: is_integer(v, 0)),
    "png": BOOLEAN,
    "jpeg": BOOLEAN,
    "formats": Rule(
        f"a list or tuple of {', '.join(Format)}",
        lambda v: is_sequence_of(v, lambda item: item in tuple(Format)),
    ),
    "widths": Rule(
        "a list or tuple of integers of at least 1",
        lambda v: is_sequence_of(v, lambda item: is_integer(item, 1)),
    ),
    "webp_quality": QUALITY,
    "avif_quality": QUALITY,
    "workers": POSITIVE,
    "cache_dir": Rule(
        "a path or None", lambda v: v is None or isinstance(v, str | Path)
    ),
    "exclude": Rule(
        "a list or tuple of glob strings",
        lambda v: is_sequence_of(v, lambda item: isinstance(item, str)),
    ),
    "overrides": Rule(
        "a mapping of glob strings to settings",
        lambda v: (
            isinstance(v, Mapping)
            and all(isinstance(k, str) and isinstance(o, Mapping) for k, o in v.items())
        ),
    ),
    "stats": BOOLEAN,
}


def check_settings(
    settings: Mapping[str, object], allowed: Sequence[str], label: str
) -> None:
    for name, value in settings.items():
        if name not in allowed:
            raise ValueError(
                f"Unknown setting {label}[{name!r}] = {value!r}: "
                f"expected one of {', '.join(allowed)}"
            )
        rule = RULES[name]
        if not rule.accepts(value):
            raise ValueError(
                f"Invalid {label}[{name!r}] = {value!r}: expected {rule.expected}"
            )


def validate(config: OptimizerConfig) -> None:
    """Reject settings that would otherwise fail, or be ignored, once per image."""
    check_settings(config, tuple(RULES), "IMAGE_OPTIMIZER")
    allowed = tuple(ImageOverrides.__annotations__)
    for pattern, overrides in config["overrides"].items():
        check_settings(overrides, allowed, f"IMAGE_OPTIMIZER['overrides'][{pattern!r}]")
