"""Run once after Pelican and its language subsites have written static files."""

import logging
import posixpath
import re
from collections.abc import Mapping
from html import escape
from pathlib import Path
from typing import Final, NamedTuple, NotRequired, Protocol, TypedDict
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from bs4.builder import ParserRejectedMarkup
from PIL import Image

from pelican import signals

from .optimizer import (
    Results,
    get_oriented_size,
    optimize,
    resolve_options,
    write_atomic,
)
from .settings import (
    DEFAULTS,
    IMAGE_DIRECTORY,
    OptimizerConfig,
    OptimizerSettings,
    validate,
)

log = logging.getLogger(__name__)
SKIP_ATTRIBUTE: Final = "data-no-optimize"
IMG_START: Final = "<img"
# A quote only opens a value right after "=", and quoted values may contain ">".
IMG_TAG: Final = re.compile(
    r"""<img(?=[\s/>])(?:=\s*+(?:"[^"]*"|'[^']*'|[^\s>"'][^\s>]*)|[^>])*+>""",
    re.IGNORECASE,
)


class SiteSettings(TypedDict):
    PATH: str
    OUTPUT_PATH: str
    SITEURL: NotRequired[str]
    IMAGE_OPTIMIZER: NotRequired[OptimizerSettings]


class Site(Protocol):
    @property
    def settings(self) -> SiteSettings: ...


class ImageTag(NamedTuple):
    """An img tag to extend, located by its offsets in the page."""

    start: int
    end: int
    attributes: Mapping[str, str]
    name: str | None
    options: OptimizerConfig
    responsive: bool


class Page(NamedTuple):
    path: Path
    html: str
    images: list[ImageTag]


def strip_query(url: str) -> str:
    return re.split(r"[?#]", url, maxsplit=1)[0]


def get_local_path(src: str, directory: str = "", siteurl: str = "") -> str | None:
    """Map a URL on a page in an output directory to a file below images."""
    url = strip_query(src)
    # Root-relative URLs of a site below a path, such as a language subsite,
    # start with that path. A plain /images/ URL there belongs to another site.
    for base in (siteurl, urlsplit(siteurl).path):
        if url.startswith(f"{base}/"):
            path = unquote(url[len(base) + 1 :])
            break
    else:
        if url.startswith("/") or ":" in url.split("/", 1)[0]:
            return None
        path = posixpath.join(directory, unquote(url))
    name = posixpath.normpath(path)
    if not name.startswith(f"{IMAGE_DIRECTORY}/") or "\x00" in name:
        return None
    return name


def find_images(
    html: str, directory: str, siteurl: str, config: OptimizerConfig
) -> list[ImageTag]:
    if IMG_START not in html.lower():
        return []
    # Browsers keep the first of duplicate attributes, Beautiful Soup the last.
    soup = BeautifulSoup(html, "html.parser", on_duplicate_attribute="ignore")
    lines = [0, *(match.end() for match in re.finditer("\n", html))]
    images: list[ImageTag] = []
    for img in soup.select(config["selector"]):
        if img.sourceline is None or img.sourcepos is None:
            continue
        tag = IMG_TAG.match(html, lines[img.sourceline - 1] + img.sourcepos)
        if not tag or img.has_attr(SKIP_ATTRIBUTE):
            continue
        # The parser and IMG_TAG disagree about where a tag like <img ="> ends.
        if images and tag.start() < images[-1].end:
            continue
        attributes = {name: str(value) for name, value in img.attrs.items()}
        name = get_local_path(attributes.get("src", "").strip(), directory, siteurl)
        options = resolve_options(name, config) if name else config
        if not options:
            continue
        responsive = (
            name is not None
            and "srcset" not in attributes
            and img.find_parent("picture") is None
        )
        images.append(
            ImageTag(tag.start(), tag.end(), attributes, name, options, responsive)
        )
    return images


def read_page(
    path: Path, root: Path, siteurl: str, config: OptimizerConfig
) -> Page | None:
    directory = path.relative_to(root).parent.as_posix()
    try:
        html = path.read_bytes().decode()
        images = find_images(html, directory, siteurl, config)
    except (UnicodeDecodeError, ParserRejectedMarkup) as error:
        log.warning("Skipping image markup in %s: %s", path, error)
        return None
    return Page(path, html, images) if images else None


def get_dimensions(path: Path, root: Path) -> tuple[int, int] | None:
    if not path.is_file() or not path.resolve().is_relative_to(root):
        return None
    try:
        with Image.open(path) as image:
            return get_oriented_size(image)
    except Exception:  # A broken photo only goes without dimensions.
        return None


def render_attributes(attributes: Mapping[str, str]) -> str:
    return "".join(f' {name}="{escape(value)}"' for name, value in attributes.items())


def render_image(tag: str, image: ImageTag, root: Path, results: Results) -> str:
    """Add to the original tag. Attributes present in any form stay the author's."""
    name, attributes, options = image.name, image.attributes, image.options
    added = {}
    if (
        options["lazy"]
        and "loading" not in attributes
        and attributes.get("fetchpriority") != "high"
    ):
        added["loading"] = "lazy"
    if options["decoding"] and "decoding" not in attributes:
        added["decoding"] = "async"
    if (
        name
        and options["dimensions"]
        and attributes.keys().isdisjoint({"width", "height"})
        and (dimensions := get_dimensions(root / name, root))
    ):
        added["width"], added["height"] = map(str, dimensions)
    start = len(IMG_START)
    tag = f"{tag[:start]}{render_attributes(added)}{tag[start:]}"
    if not name or not image.responsive or name not in results:
        return tag
    # Derivatives append a suffix to the original name, so the author's URL stays
    # valid as the prefix. Spaces would separate candidates in srcset.
    url = strip_query(attributes["src"].strip()).replace(" ", "%20")
    filename = posixpath.basename(name)
    sources = ""
    for kind, variants in results[name]["sources"].items():
        source = {
            "type": f"image/{kind}",
            "srcset": ", ".join(
                f"{url}{file.removeprefix(filename)} {width}w"
                for width, file in sorted(variants.items())
            ),
            "sizes": attributes.get("sizes") or options["sizes"],
        }
        sources += f"<source{render_attributes(source)}>"
    return f"<picture>{sources}{tag}</picture>" if sources else tag


def update_markup(page: Page, root: Path, results: Results) -> None:
    pieces = []
    end = 0
    for image in page.images:
        pieces.append(page.html[end : image.start])
        tag = page.html[image.start : image.end]
        pieces.append(render_image(tag, image, root, results))
        end = image.end
    html = "".join(pieces) + page.html[end:]
    if html != page.html:
        write_atomic(page.path, html.encode())


def finalize(pelican: Site) -> None:
    settings = pelican.settings
    config: OptimizerConfig = {
        **DEFAULTS,
        **settings.get("IMAGE_OPTIMIZER", OptimizerSettings()),
    }
    validate(config)
    root = Path(settings["OUTPUT_PATH"]).resolve()
    if not (root / IMAGE_DIRECTORY).is_dir():
        return
    source = Path(settings["PATH"]).resolve()
    siteurl = settings.get("SITEURL", "").rstrip("/")
    pages: list[Page] = []
    if config["markup"]:
        paths = {p.resolve() for p in root.rglob("*.html") if p.is_file()}
        for path in sorted(paths):
            if path.is_relative_to(root) and (
                page := read_page(path, root, siteurl, config)
            ):
                pages.append(page)
    results: Results = {}
    if config["enabled"]:
        referenced = {
            image.name
            for page in pages
            for image in page.images
            if image.name and image.responsive
        }
        results = optimize(source, root, config, referenced)
    for page in pages:
        update_markup(page, root, results)


def register() -> None:
    signals.finalized.connect(finalize)
