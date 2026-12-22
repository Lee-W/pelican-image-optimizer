"""Generate independent renditions from the original, including on incremental builds."""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter

from PIL import Image, ImageOps, features

log = logging.getLogger(__name__)
DEFAULTS = dict(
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
    formats=("webp",),
    widths=(640, 1280, 1920),
    webp_quality=82,
    avif_quality=65,
    workers=4,
    cache_dir=".cache/image-optimizer",
    exclude=(),
    overrides={},
    stats=True,
)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
    try:
        tmp.chmod(0o644)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def options(name, config):
    if any(fnmatchcase(name, pattern) for pattern in config["exclude"]):
        return None
    for pattern, settings in config["overrides"].items():
        if fnmatchcase(name, pattern):
            config = config | settings
    return config


def process(src, dst, config, responsive):
    raw = src.read_bytes()
    result = dict(
        original=len(raw), fallback=len(raw), extra=0, hits=0, misses=0, sources={}
    )
    if len(raw) < config["min_bytes"]:
        return result
    cache = config["cache_dir"]
    digest = hashlib.sha256(raw).hexdigest()
    with Image.open(BytesIO(raw)) as original:
        fmt = "JPEG" if original.format == "MPO" else original.format
        if (
            fmt not in ("PNG", "JPEG")
            or not config[fmt.lower()]
            or (fmt == "PNG" and getattr(original, "is_animated", False))
        ):
            return result
        if fmt == "PNG" and (
            original.mode not in ("RGB", "RGBA", "L", "LA", "P") or raw[24] != 8
        ):
            return result
        if fmt == "JPEG" and original.mode not in ("RGB", "L"):
            return result
        photo = None

        def encode(kind, limit, quality):
            nonlocal photo
            spec = (
                2,
                digest,
                Image.__version__,
                features.version("jpg"),
                features.version("webp"),
                features.version("avif") if kind == "AVIF" else None,
                kind,
                limit,
                quality,
            )
            key = hashlib.sha256(repr(spec).encode()).hexdigest()
            path = Path(cache) / key[:2] / key if cache else None
            if path and path.is_file():
                saved = path.read_bytes()
                if (
                    len(saved) >= 32
                    and hashlib.sha256(saved[32:]).digest() == saved[:32]
                ):
                    result["hits"] += 1
                    return saved[32:]
            result["misses"] += 1
            if photo is None:
                photo = ImageOps.exif_transpose(original)
            image = photo
            kwargs = {"icc_profile": image.info.get("icc_profile")}
            if kind == "PNG":
                kwargs["optimize"] = True
            else:
                if kind == "JPEG":
                    image = photo.copy()
                    image.thumbnail((limit, limit), Image.Resampling.LANCZOS)
                    kwargs["optimize"] = True
                elif limit < photo.width:
                    image = photo.resize(
                        (limit, max(1, round(photo.height * limit / photo.width))),
                        Image.Resampling.LANCZOS,
                    )
                kwargs["quality"] = quality
                if kind == "AVIF" and not features.check("avif"):
                    raise ValueError("AVIF encoder unavailable")
                if kind == "AVIF":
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
                size if fmt == "JPEG" else None,
                config["jpeg_quality"] if fmt == "JPEG" else None,
            )
            or raw
        )
        if fallback != raw or dst.read_bytes() != raw:
            write(dst, fallback)
        result["fallback"] = len(fallback)
        if fmt == "JPEG" and responsive:
            with Image.open(BytesIO(fallback)) as final:
                w, h = oriented_size(final)
            maximum = min(w, max(1, round(w * size / max(w, h))))
            widths = {min(maximum, n) for n in config["widths"]}
            for kind in config["formats"]:
                variants = {}
                for width in sorted(widths, reverse=True):
                    data = encode(kind.upper(), width, config[kind + "_quality"])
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


def oriented_size(image):
    return image.size[::-1] if image.getexif().get(274) in (5, 6, 7, 8) else image.size


def optimize(source, output, config, referenced):
    start = perf_counter()
    if (
        output == source
        or output.is_relative_to(source)
        or source.is_relative_to(output)
    ):
        raise ValueError("Separate Pelican output from the source tree")
    if (
        not set(config["formats"]) <= {"webp", "avif"}
        or min([config["max_size"], *config["widths"]]) < 1
    ):
        raise ValueError("Expected webp or avif")

    def task(dst):
        name = dst.relative_to(output).as_posix()
        src = source / name
        opts = options(name, config)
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
        for p in (output / "images").rglob("*")
        if p.suffix.lower() in {".jpg", ".jpeg", ".png"} and p.is_file()
    ]
    with ThreadPoolExecutor(max_workers=config["workers"]) as pool:
        results = {k: v for k, v in pool.map(task, files) if v}
    totals = {
        k: sum(r[k] for r in results.values())
        for k in ("original", "fallback", "extra", "hits", "misses")
    }
    if config["stats"]:
        print(
            f"Image optimizer: {len(results)}/{len(files)} files, {totals}, {perf_counter() - start:.2f}s"
        )
    return results
