"""Generate independent renditions from the original, including on incremental builds."""

import hashlib
import logging
from collections.abc import Set
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from typing import Final, Literal, TypedDict

from PIL import ExifTags, Image, ImageOps, features
from PIL import __version__ as PILLOW_VERSION

from pelican.plugins.image_optimizer.settings import (
    EXTENSIONS,
    IMAGE_DIRECTORY,
    JPEG,
    MPO,
    PNG,
    Format,
    OptimizerConfig,
)

log = logging.getLogger(__name__)
CACHE_VERSION: Final = 2
DIGEST_SIZE: Final = hashlib.sha256().digest_size


class ImageResult(TypedDict):
    original: int
    fallback: int
    extra: int
    hits: int
    misses: int
    sources: dict[Format, dict[int, str]]


Results = dict[str, ImageResult]
Metric = Literal["original", "fallback", "extra", "hits", "misses"]
METRICS: Final[tuple[Metric, ...]] = ("original", "fallback", "extra", "hits", "misses")


def write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
    try:
        tmp.chmod(0o644)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def resolve_options(name: str, config: OptimizerConfig) -> OptimizerConfig | None:
    if any(fnmatchcase(name, pattern) for pattern in config["exclude"]):
        return None
    for pattern, settings in config["overrides"].items():
        if fnmatchcase(name, pattern):
            config = {**config, **settings}
    return config


def process(
    src: Path, dst: Path, config: OptimizerConfig, responsive: bool
) -> ImageResult:
    raw = src.read_bytes()
    result = ImageResult(
        original=len(raw), fallback=len(raw), extra=0, hits=0, misses=0, sources={}
    )
    if len(raw) < config["min_bytes"]:
        return result
    cache = config["cache_dir"]
    digest = hashlib.sha256(raw).hexdigest()
    with Image.open(BytesIO(raw)) as original:
        fmt = JPEG if original.format == MPO else original.format
        if (
            fmt not in (PNG, JPEG)
            or (fmt == JPEG and not config["jpeg"])
            or (fmt == PNG and not config["png"])
            or (fmt == PNG and getattr(original, "is_animated", False))
        ):
            return result
        if fmt == PNG and (
            original.mode not in ("RGB", "RGBA", "L", "LA", "P") or raw[24] != 8
        ):
            return result
        if fmt == JPEG and original.mode not in ("RGB", "L"):
            return result
        photo: Image.Image | None = None

        def encode(kind: str, limit: int | None, quality: int | None) -> bytes:
            nonlocal photo
            spec = (
                CACHE_VERSION,
                digest,
                PILLOW_VERSION,
                features.version("jpg"),
                features.version(Format.WEBP.value),
                features.version(Format.AVIF.value)
                if kind == Format.AVIF.name
                else None,
                kind,
                limit,
                quality,
            )
            key = hashlib.sha256(repr(spec).encode()).hexdigest()
            path = Path(cache) / key[:2] / key if cache else None
            if path and path.is_file():
                saved = path.read_bytes()
                if (
                    len(saved) >= DIGEST_SIZE
                    and hashlib.sha256(saved[DIGEST_SIZE:]).digest()
                    == saved[:DIGEST_SIZE]
                ):
                    result["hits"] += 1
                    return saved[DIGEST_SIZE:]
            result["misses"] += 1
            if photo is None:
                photo = ImageOps.exif_transpose(original)
            image = photo
            kwargs: dict[str, object] = {"icc_profile": image.info.get("icc_profile")}
            if kind == PNG:
                kwargs["optimize"] = True
            else:
                assert limit is not None and quality is not None
                if kind == JPEG:
                    image = photo.copy()
                    image.thumbnail((limit, limit), Image.Resampling.LANCZOS)
                    kwargs["optimize"] = True
                elif limit < photo.width:
                    image = photo.resize(
                        (limit, max(1, round(photo.height * limit / photo.width))),
                        Image.Resampling.LANCZOS,
                    )
                kwargs["quality"] = quality
                if kind == Format.AVIF.name and not features.check(Format.AVIF.value):
                    raise ValueError("AVIF encoder unavailable")
                if kind == Format.AVIF.name:
                    kwargs["max_threads"] = 1
            buf = BytesIO()
            image.save(buf, kind, **kwargs)
            data = buf.getvalue()
            if len(data) >= len(raw):
                data = b""
            if path:
                write(path, hashlib.sha256(data).digest() + data)
            return data

        size = config["max_size"]
        fallback = (
            encode(
                fmt,
                size if fmt == JPEG else None,
                config["jpeg_quality"] if fmt == JPEG else None,
            )
            or raw
        )
        if fallback != raw or dst.read_bytes() != raw:
            write(dst, fallback)
        result["fallback"] = len(fallback)
        if fmt == JPEG and responsive:
            with Image.open(BytesIO(fallback)) as final:
                w, h = get_oriented_size(final)
            maximum = min(w, max(1, round(w * size / max(w, h))))
            widths = {min(maximum, n) for n in config["widths"]}
            for value in config["formats"]:
                kind = Format(value)
                quality = (
                    config["webp_quality"]
                    if kind is Format.WEBP
                    else config["avif_quality"]
                )
                variants: dict[int, str] = {}
                for width in sorted(widths, reverse=True):
                    data = encode(kind.name, width, quality)
                    if not data or len(data) >= len(fallback):
                        if not variants:
                            break
                        continue
                    name = f"{dst.name}.{width}.{kind}"
                    if src.with_name(name).exists():
                        continue
                    write(dst.with_name(name), data)
                    result["extra"] += len(data)
                    variants[width] = name
                if variants:
                    result["sources"][kind] = variants
    return result


def get_oriented_size(image: Image.Image) -> tuple[int, int]:
    return (
        (image.height, image.width)
        if image.getexif().get(ExifTags.Base.Orientation) in (5, 6, 7, 8)
        else image.size
    )


def optimize(
    source: Path, output: Path, config: OptimizerConfig, referenced: Set[str]
) -> Results:
    start = perf_counter()
    if (
        output == source
        or output.is_relative_to(source)
        or source.is_relative_to(output)
    ):
        raise ValueError("Separate Pelican output from the source tree")
    if not set(config["formats"]) <= set(Format):
        raise ValueError(f"Expected one of {', '.join(Format)}")
    if min([config["max_size"], *config["widths"]]) < 1:
        raise ValueError("Image dimensions must be positive")

    def process_file(dst: Path) -> tuple[str, ImageResult | None]:
        name = dst.relative_to(output).as_posix()
        src = source / name
        opts = resolve_options(name, config)
        if (
            not opts
            or not src.is_file()
            or not src.resolve().is_relative_to(source)
            or not dst.resolve().is_relative_to(output)
        ):
            return name, None
        try:
            return name, process(src, dst, opts, name in referenced)
        except (
            OSError,
            ValueError,
            SyntaxError,
            Image.DecompressionBombError,
        ) as error:
            log.warning("Keeping original %s: %s", name, error)
            write(dst, src.read_bytes())
            return name, None

    files = [
        p
        for p in (output / IMAGE_DIRECTORY).rglob("*")
        if p.suffix.lower() in EXTENSIONS and p.is_file()
    ]
    with ThreadPoolExecutor(max_workers=config["workers"]) as pool:
        results = {k: v for k, v in pool.map(process_file, files) if v}
    totals = {k: sum(r[k] for r in results.values()) for k in METRICS}
    if config["stats"]:
        print(
            f"Image optimizer: {len(results)}/{len(files)} files, {totals}, {perf_counter() - start:.2f}s"
        )
    return results
