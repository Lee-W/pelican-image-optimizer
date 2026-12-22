"""Run once after Pelican and its language subsites have written static files."""

import re
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from pelican import signals

from .optimizer import DEFAULTS, optimize, options, oriented_size


def local(src):
    try:
        parts = urlsplit(src)
    except ValueError:
        return None
    name = unquote(parts.path).removeprefix("/")
    if (
        parts.scheme
        or parts.netloc
        or not parts.path.startswith("/images/")
        or ".." in Path(name).parts
        or "\x00" in name
    ):
        return None
    return name


def markup(page, root, config, results):
    html = page.read_text(encoding="utf-8")
    if "<img" not in html or (
        config["selector"] == ".post-content img"
        and not re.search(r"""class=["'][^"']*\bpost-content\b""", html)
    ):
        return
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for img in soup.select(config["selector"]):
        name = local(img.get("src", ""))
        if img.has_attr("data-no-optimize"):
            continue
        opts = options(name, config) if name else config
        if not opts:
            continue
        if (
            opts["lazy"]
            and not img.get("loading")
            and img.get("fetchpriority") != "high"
        ):
            img["loading"] = "lazy"
            changed = True
        if opts["decoding"] and not img.get("decoding"):
            img["decoding"] = "async"
            changed = True
        if not name:
            continue
        path = root / name
        if not path.is_file() or not path.resolve().is_relative_to(root):
            continue
        if opts["dimensions"] and not (img.get("width") or img.get("height")):
            try:
                with Image.open(path) as image:
                    w, h = oriented_size(image)
                img["width"], img["height"] = str(w), str(h)
                changed = True
            except (OSError, Image.DecompressionBombError):
                pass
        sources = results.get(name, {}).get("sources")
        if not sources or img.find_parent("picture") or img.has_attr("srcset"):
            continue
        picture = soup.new_tag("picture")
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
                        "srcset": srcset,
                        "sizes": img.get("sizes", opts["sizes"]),
                    },
                )
            )
        changed = True
    if changed:
        page.write_text(str(soup), encoding="utf-8")


def finalize(pelican):
    settings = pelican.settings
    if "images" not in settings["STATIC_PATHS"]:
        return
    config = DEFAULTS | settings.get("IMAGE_OPTIMIZER", {})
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
    results = {}
    if config["enabled"]:
        referenced = set()
        for page in pages:
            html = page.read_text(encoding="utf-8")
            for src in re.findall(
                r"""<img\b[^>]*?\ssrc=["']([^"']+)""", html, re.IGNORECASE
            ):
                if name := local(src):
                    referenced.add(name)
        results = optimize(source, root, config, referenced)
    for page in pages:
        markup(page, root, config, results)


def register():
    signals.finalized.connect(finalize)
