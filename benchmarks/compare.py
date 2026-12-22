"""Run from a blog root. All files are generated in a temporary directory."""

import argparse
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from pelican.plugins.image_optimizer.optimizer import DEFAULTS, optimize

parser = argparse.ArgumentParser()
parser.add_argument("content", type=Path)
parser.add_argument("--count", type=int, default=10)
args = parser.parse_args()
photos = sorted(
    [
        p
        for p in (args.content / "images").rglob("*")
        if p.suffix.lower() in (".jpg", ".jpeg") and p.stat().st_size > 500000
    ],
    key=lambda p: (p.stat().st_size, str(p)),
)
if args.count < 1 or len(photos) < args.count + 1:
    parser.error("Provide at least count + 1 JPEG images larger than 500 KB")
with TemporaryDirectory() as work:
    source = Path(work).resolve() / "content"
    target = source.parent / "output"
    (source / "images").mkdir(parents=True)
    names = set()
    for i, p in enumerate(
        photos[:: max(1, len(photos) // (args.count + 1))][: args.count + 1]
    ):
        name = f"images/{i}.jpg"
        shutil.copyfile(p, source / name)
        names.add(name)
    extra = name
    names.remove(extra)
    for label, formats, workers in (
        ("JPEG", [], 1),
        ("WebP", ["webp"], 1),
        ("AVIF", ["avif"], 1),
        ("parallel", ["webp"], 4),
        ("warm", ["webp"], 4),
        ("incremental", ["webp"], 4),
    ):
        if label == "incremental":
            names.add(extra)
        for n in names:
            (target / n).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / n, target / n)
        print(label, flush=True)
        opts = DEFAULTS | dict(
            formats=formats,
            workers=workers,
            cache_dir=source.parent / "cache" if workers > 1 else None,
        )
        optimize(source, target, opts, names)
