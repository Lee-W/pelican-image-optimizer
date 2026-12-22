"""Run once after Pelican and its language subsites have written static files."""

import re
from pathlib import Path
from typing import Final, NotRequired, Protocol, TypedDict
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from pelican import signals
from pelican.plugins.image_optimizer.optimizer import (
    Results,
    get_oriented_size,
    optimize,
    resolve_options,
)
from pelican.plugins.image_optimizer.settings import (
    ARTICLE_SELECTOR,
    DEFAULTS,
    IMAGE_DIRECTORY,
    OptimizerConfig,
    OptimizerSettings,
)

UTF8: Final = "utf-8"
SIZES: Final = "sizes"
SRCSET: Final = "srcset"
PICTURE: Final = "picture"
DECODING: Final = "decoding"
LOADING: Final = "loading"
IMAGE_PREFIX: Final = f"/{IMAGE_DIRECTORY}/"
SKIP_ATTRIBUTE: Final = "data-no-optimize"
IMG_SOURCE: Final = re.compile(r"""<img\b[^>]*?\ssrc=["']([^"']+)""", re.IGNORECASE)


class SiteSettings(TypedDict):
    PATH: str
    OUTPUT_PATH: str
    STATIC_PATHS: list[str]
    IMAGE_OPTIMIZER: NotRequired[OptimizerSettings]


class Site(Protocol):
    @property
    def settings(self) -> SiteSettings: ...


def get_local_path(src: str) -> str | None:
    try:
        parts = urlsplit(src)
    except ValueError:
        return None
    name = unquote(parts.path).removeprefix("/")
    if (
        parts.scheme
        or parts.netloc
        or not parts.path.startswith(IMAGE_PREFIX)
        or ".." in Path(name).parts
        or "\x00" in name
    ):
        return None
    return name


def update_markup(
    page: Path, root: Path, config: OptimizerConfig, results: Results
) -> None:
    html = page.read_text(encoding=UTF8)
    if "<img" not in html or (
        config["selector"] == ARTICLE_SELECTOR
        and not re.search(r"""class=["'][^"']*\bpost-content\b""", html)
    ):
        return
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for img in soup.select(config["selector"]):
        name = get_local_path(str(img.get("src", "")))
        if img.has_attr(SKIP_ATTRIBUTE):
            continue
        opts = resolve_options(name, config) if name else config
        if not opts:
            continue
        if opts["lazy"] and not img.get(LOADING) and img.get("fetchpriority") != "high":
            img[LOADING] = "lazy"
            changed = True
        if opts["decoding"] and not img.get(DECODING):
            img[DECODING] = "async"
            changed = True
        if not name:
            continue
        path = root / name
        if not path.is_file() or not path.resolve().is_relative_to(root):
            continue
        if opts["dimensions"] and not (img.get("width") or img.get("height")):
            try:
                with Image.open(path) as image:
                    w, h = get_oriented_size(image)
                img["width"], img["height"] = str(w), str(h)
                changed = True
            except (OSError, Image.DecompressionBombError):
                pass
        sources = results[name]["sources"] if name in results else None
        if not sources or img.find_parent(PICTURE) or img.has_attr(SRCSET):
            continue
        picture = soup.new_tag(PICTURE)
        img.wrap(picture)
        for kind, variants in sources.items():
            srcset = ", ".join(
                f"/{quote(str(Path(name).with_name(file)))} {width}w"
                for width, file in sorted(variants.items())
            )
            img.insert_before(
                soup.new_tag(
                    "source",
                    attrs={
                        "type": "image/" + kind,
                        SRCSET: srcset,
                        SIZES: str(img.get(SIZES) or opts["sizes"]),
                    },
                )
            )
        changed = True
    if changed:
        page.write_text(str(soup), encoding=UTF8)


def finalize(pelican: Site) -> None:
    settings = pelican.settings
    if IMAGE_DIRECTORY not in settings["STATIC_PATHS"]:
        return
    config: OptimizerConfig = {
        **DEFAULTS,
        **settings.get("IMAGE_OPTIMIZER", OptimizerSettings()),
    }
    root = Path(settings["OUTPUT_PATH"]).resolve()
    source = Path(settings["PATH"]).resolve()
    pages = (
        [
            p
            for p in root.rglob("*.html")
            if p.is_file() and p.resolve().is_relative_to(root)
        ]
        if config["markup"]
        else []
    )
    results: Results = {}
    if config["enabled"]:
        referenced: set[str] = set()
        for page in pages:
            html = page.read_text(encoding=UTF8)
            for src in IMG_SOURCE.findall(html):
                if name := get_local_path(src):
                    referenced.add(name)
        results = optimize(source, root, config, referenced)
    for page in pages:
        update_markup(page, root, config, results)


def register() -> None:
    signals.finalized.connect(finalize)
