"""Generate independent renditions from the original, including on incremental builds."""

import hashlib
import logging
from collections import Counter
from collections.abc import Callable, Set
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from functools import cache
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import perf_counter
from typing import Final, Literal, TypedDict

from PIL import ExifTags, Image, ImageOps, features
from PIL import __version__ as PILLOW_VERSION

from .settings import (
    EXTENSIONS,
    IMAGE_DIRECTORY,
    JPEG,
    MPO,
    PNG,
    CachePath,
    Format,
    OptimizerConfig,
    validate,
)

log = logging.getLogger(__name__)
CACHE_VERSION: Final = 3
DIGEST_SIZE: Final = hashlib.sha256().digest_size
# Signature (8), IHDR length and type (8), width and height (8) come first.
PNG_BIT_DEPTH_OFFSET: Final = 24


class ImageResult(TypedDict):
    original: int
    fallback: int
    extra: int
    hits: int
    misses: int
    sources: dict[Format, dict[int, str]]


Results = dict[str, ImageResult]
Skipped = Literal["excluded", "failed", "not from content"]


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_bytes(data)
        tmp.chmod(0o644)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_if_changed(path: Path, data: bytes) -> None:
    if path.read_bytes() != data:
        write_atomic(path, data)


class RenditionCache:
    """Checksummed encoder output. A broken cache costs time, never results."""

    def __init__(self, directory: CachePath) -> None:
        self.directory = Path(directory) if directory else None
        self.lock = Lock()
        self.warned = False

    def load(self, key: str) -> bytes | None:
        if not self.directory:
            return None
        try:
            saved = (self.directory / key[:2] / key).read_bytes()
        except OSError:
            return None
        digest, data = saved[:DIGEST_SIZE], saved[DIGEST_SIZE:]
        return data if hashlib.sha256(data).digest() == digest else None

    def store(self, key: str, data: bytes) -> None:
        if not self.directory:
            return
        try:
            write_atomic(
                self.directory / key[:2] / key, hashlib.sha256(data).digest() + data
            )
        except OSError as error:
            with self.lock:
                if not self.warned:
                    log.warning("Cannot write image cache: %s", error)
                self.warned = True


def resolve_options(name: str, config: OptimizerConfig) -> OptimizerConfig | None:
    if any(fnmatchcase(name, pattern) for pattern in config["exclude"]):
        return None
    for pattern, settings in config["overrides"].items():
        if fnmatchcase(name, pattern):
            config = {**config, **settings}
    return config


def get_oriented_size(image: Image.Image) -> tuple[int, int]:
    return (
        (image.height, image.width)
        if image.getexif().get(ExifTags.Base.Orientation) in (5, 6, 7, 8)
        else image.size
    )


def get_supported_format(image: Image.Image, raw: bytes) -> str | None:
    if image.format in (JPEG, MPO):
        return JPEG if image.mode in ("RGB", "L") else None
    if (
        image.format == PNG
        and image.mode in ("RGB", "RGBA", "L", "LA", "P")
        and raw[PNG_BIT_DEPTH_OFFSET] == 8
        and not getattr(image, "is_animated", False)
    ):
        return PNG
    return None


def get_cache_key(
    digest: str, kind: str, limit: int | None, quality: int | None
) -> str:
    spec = (
        CACHE_VERSION,
        digest,
        PILLOW_VERSION,
        features.version("jpg"),
        features.version(Format.WEBP.value),
        features.version(Format.AVIF.value) if kind == Format.AVIF.name else None,
        kind,
        limit,
        quality,
    )
    return hashlib.sha256(repr(spec).encode()).hexdigest()


def encode_png(photo: Image.Image) -> bytes:
    buf = BytesIO()
    photo.save(buf, PNG, optimize=True, icc_profile=photo.info.get("icc_profile"))
    return buf.getvalue()


def encode_photo(photo: Image.Image, kind: str, limit: int, quality: int) -> bytes:
    """Limit the long edge of a JPEG, but the width of a responsive derivative."""
    options: dict[str, object] = {
        "quality": quality,
        "icc_profile": photo.info.get("icc_profile"),
    }
    if kind == JPEG:
        photo = photo.copy()
        photo.thumbnail((limit, limit), Image.Resampling.LANCZOS)
        options |= {"optimize": True, "comment": b""}
    elif limit < photo.width:
        height = max(1, round(photo.height * limit / photo.width))
        photo = photo.resize((limit, height), Image.Resampling.LANCZOS)
    if kind == Format.AVIF.name:
        options["max_threads"] = 1
    buf = BytesIO()
    photo.save(buf, kind, **options)
    return buf.getvalue()


def process_image(
    src: Path,
    dst: Path,
    config: OptimizerConfig,
    renditions: RenditionCache,
    responsive: bool,
) -> ImageResult:
    raw = src.read_bytes()
    result = ImageResult(
        original=len(raw), fallback=len(raw), extra=0, hits=0, misses=0, sources={}
    )
    if len(raw) < config["min_bytes"]:
        return result
    digest = hashlib.sha256(raw).hexdigest()
    derivatives: dict[Path, bytes] = {}
    with Image.open(BytesIO(raw)) as original:
        fmt = get_supported_format(original, raw)
        if not fmt or not (config["jpeg"] if fmt == JPEG else config["png"]):
            return result

        @cache
        def load_photo() -> Image.Image:
            return ImageOps.exif_transpose(original)

        def cached(
            kind: str,
            limit: int | None,
            quality: int | None,
            encode: Callable[[], bytes],
        ) -> bytes:
            """Return an empty result when encoding does not beat the original."""
            key = get_cache_key(digest, kind, limit, quality)
            data = renditions.load(key)
            if data is not None:
                result["hits"] += 1
                return data
            result["misses"] += 1
            data = encode()
            if len(data) >= len(raw):
                data = b""
            renditions.store(key, data)
            return data

        def cached_photo(kind: str, limit: int, quality: int) -> bytes:
            return cached(
                kind,
                limit,
                quality,
                lambda: encode_photo(load_photo(), kind, limit, quality),
            )

        size = config["max_size"]
        if fmt == PNG:
            fallback = cached(PNG, None, None, lambda: encode_png(load_photo())) or raw
        else:
            fallback = cached_photo(JPEG, size, config["jpeg_quality"]) or raw
        result["fallback"] = len(fallback)
        if fmt == JPEG and responsive:
            with Image.open(BytesIO(fallback)) as final:
                w, h = get_oriented_size(final)
            maximum = min(w, max(1, round(w * size / max(w, h))))
            # Without the full width, large screens would get a smaller image
            # from srcset than from the fallback.
            widths = {maximum, *(n for n in config["widths"] if n < maximum)}
            for value in config["formats"]:
                kind = Format(value)
                quality = (
                    config["webp_quality"]
                    if kind is Format.WEBP
                    else config["avif_quality"]
                )
                variants: dict[int, str] = {}
                for width in sorted(widths, reverse=True):
                    name = f"{dst.name}.{width}.{kind}"
                    data = cached_photo(kind.name, width, quality)
                    if (
                        not data
                        or len(data) >= len(fallback)
                        or src.with_name(name).exists()
                    ):
                        if not variants:
                            break
                        continue
                    derivatives[dst.with_name(name)] = data
                    result["extra"] += len(data)
                    variants[width] = name
                if variants:
                    result["sources"][kind] = variants
    try:
        for path, data in derivatives.items():
            write_atomic(path, data)
        write_if_changed(dst, fallback)
    except OSError:
        for path in derivatives:
            path.unlink(missing_ok=True)
        raise
    return result


def print_stats(outcomes: dict[str, ImageResult | Skipped], seconds: float) -> None:
    counts: Counter[str] = Counter()
    totals: Counter[str] = Counter()
    for outcome in outcomes.values():
        if isinstance(outcome, str):
            counts[outcome] += 1
            continue
        smaller = outcome["fallback"] < outcome["original"] or outcome["sources"]
        counts["optimized" if smaller else "unchanged"] += 1
        for name, value in outcome.items():
            if isinstance(value, int):
                totals[name] += value
    statuses = ("optimized", "unchanged", "excluded", "not from content", "failed")
    print(
        f"Image optimizer: {len(outcomes)} files "
        f"({', '.join(f'{counts[status]} {status}' for status in statuses)}); "
        f"{totals['original']} bytes in, {totals['fallback']} bytes out, "
        f"{totals['extra']} bytes of derivatives; "
        f"{totals['hits']} cache hits, {totals['misses']} misses; {seconds:.2f} s"
    )


def check_avif_encoder(config: OptimizerConfig) -> None:
    formats = {"IMAGE_OPTIMIZER['formats']": config["formats"]}
    for pattern, overrides in config["overrides"].items():
        label = f"IMAGE_OPTIMIZER['overrides'][{pattern!r}]['formats']"
        formats[label] = overrides.get("formats", ())
    names = [name for name, values in formats.items() if Format.AVIF in values]
    if names and not features.check(Format.AVIF.value):
        raise ValueError(
            "This Pillow installation has no AVIF encoder. "
            f"Remove 'avif' from {', '.join(names)}, or install Pillow with AVIF support"
        )


def optimize(
    source: Path, output: Path, config: OptimizerConfig, referenced: Set[str]
) -> Results:
    start = perf_counter()
    validate(config)
    check_avif_encoder(config)
    if (
        output == source
        or output.is_relative_to(source)
        or source.is_relative_to(output)
    ):
        raise ValueError("Separate Pelican output from the source tree")
    renditions = RenditionCache(config["cache_dir"])

    def process_output_file(dst: Path) -> tuple[str, ImageResult | Skipped]:
        name = dst.relative_to(output).as_posix()
        src = source / name
        opts = resolve_options(name, config)
        if not opts:
            return name, "excluded"
        if (
            not src.is_file()
            or not src.resolve().is_relative_to(source)
            or not dst.resolve().is_relative_to(output)
        ):
            return name, "not from content"
        try:
            return name, process_image(src, dst, opts, renditions, name in referenced)
        except Exception as error:  # One bad photo must not stop the build.
            log.warning(
                "Keeping original %s: %s: %s", name, type(error).__name__, error
            )
            write_if_changed(dst, src.read_bytes())
            return name, "failed"

    files = [
        p
        for p in (output / IMAGE_DIRECTORY).rglob("*")
        if p.suffix.lower() in EXTENSIONS and p.is_file()
    ]
    with ThreadPoolExecutor(max_workers=config["workers"]) as pool:
        outcomes = dict(pool.map(process_output_file, files))
    if config["stats"]:
        print_stats(outcomes, perf_counter() - start)
    return {k: v for k, v in outcomes.items() if not isinstance(v, str)}
