import os
import re
import struct
import subprocess
import sys
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from errno import ENOSPC
from io import BytesIO
from pathlib import Path
from shutil import copytree
from typing import NamedTuple, Unpack, cast
from urllib.parse import unquote
from zipfile import ZipFile

import pytest
from bs4 import BeautifulSoup
from bs4.builder import ParserRejectedMarkup
from PIL import ExifTags, Image, features

from pelican.plugins import image_optimizer
from pelican.plugins.image_optimizer import (
    SiteSettings,
    finalize,
    get_local_path,
    settings,
)
from pelican.plugins.image_optimizer.optimizer import (
    ImageResult,
    optimize,
    resolve_options,
)
from pelican.plugins.image_optimizer.settings import (
    DEFAULTS,
    OptimizerConfig,
    OptimizerSettings,
)


@dataclass
class FakeApp:
    settings: SiteSettings


class Fixture(NamedTuple):
    content: Path
    output: Path
    app: FakeApp


@pytest.fixture
def site(tmp_path: Path) -> Fixture:
    src = tmp_path / "content"
    root = tmp_path / "output"
    (src / "images").mkdir(parents=True)
    exif = Image.Exif()
    exif[274] = 6
    Image.effect_noise((900, 1200), 50).convert("RGB").save(
        src / "images/test one.jpg", quality=98, exif=exif, icc_profile=b"test-profile"
    )
    Image.new("RGBA", (250, 200), "red").save(src / "images/test.png", compress_level=0)
    copytree(src, root)
    (
        root / "index.html"
    ).write_text("""<article><img src="/images/test%20one.jpg?x=2" loading="eager" alt="test">
    <img src="/images/test.png"><img src="/images/test.png" data-no-optimize>
    <img src="https://other/images/test.png"><picture><img src="/images/test%20one.jpg"></picture></article>""")
    settings = SiteSettings(
        PATH=str(src),
        OUTPUT_PATH=str(root),
        IMAGE_OPTIMIZER=OptimizerSettings(
            enabled=True,
            max_size=800,
            widths=[320, 640, 1280],
            cache_dir=str(tmp_path / "cache"),
        ),
    )
    return Fixture(src, root, FakeApp(settings))


def test_full(site: Fixture) -> None:
    src, root, app = site
    original = (src / "images/test one.jpg").read_bytes()
    finalize(app)
    page = root / "index.html"
    soup = BeautifulSoup(page.read_text(), "html.parser")
    assert (src / "images/test one.jpg").read_bytes() == original
    assert soup.img is not None and soup.source is not None
    assert soup.img["loading"] == "eager"
    assert soup.img["alt"] == "test"
    assert soup.img["width"] == "800" and soup.img["height"] == "600"
    assert soup.source["type"] == "image/webp"
    assert len(soup.select("picture")) == 2
    assert "test%20one.jpg.320.webp 320w" in soup.source["srcset"]
    assert soup.select("img")[2].get("loading") is None
    assert soup.select("img")[3].get("width") is None
    with Image.open(root / "images/test one.jpg") as img:
        assert img.info["icc_profile"] == b"test-profile"
    with (
        Image.open(src / "images/test.png") as a,
        Image.open(root / "images/test.png") as b,
    ):
        assert a.tobytes() == b.tobytes()
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    finalize(app)
    assert all(p.read_bytes() == data for p, data in before.items())


def test_cache(site: Fixture) -> None:
    src, root, app = site
    name = "images/test one.jpg"

    def run(**opts: Unpack[OptimizerSettings]) -> ImageResult:
        config: OptimizerConfig = {
            **DEFAULTS,
            **app.settings["IMAGE_OPTIMIZER"],
            **opts,
        }
        return optimize(src, root, config, {name})[name]

    assert run()["misses"] == 4
    assert run()["hits"] == 4
    assert run(webp_quality=73)["hits"] == 1
    assert run(jpeg_quality=93)["hits"] == 3
    for p in (src.parent / "cache").glob("*/*"):
        p.write_bytes(b"corrupt")
    assert run()["misses"] == 4
    assert run(cache_dir=None)["hits"] == 0


def test_local(site: Fixture) -> None:
    src, root, app = site
    app.settings["IMAGE_OPTIMIZER"]["enabled"] = False
    finalize(app)
    assert not list(root.rglob("*.webp"))
    assert (src / "images/test one.jpg").read_bytes() == (
        root / "images/test one.jpg"
    ).read_bytes()
    assert 'width="1200"' in (root / "index.html").read_text()


def test_exclusions(site: Fixture, caplog: pytest.LogCaptureFixture) -> None:
    src, root, app = site
    add_image(site, "bad.jpg", b"x" * 40000)
    app.settings["IMAGE_OPTIMIZER"].update(
        {"exclude": ["images/test*.jpg"], "overrides": {"images/*.png": {"png": False}}}
    )
    finalize(app)
    for p in (src / "images").iterdir():
        assert p.read_bytes() == (root / "images" / p.name).read_bytes()
    assert "Keeping original images/bad.jpg: UnidentifiedImageError" in caplog.text


@pytest.mark.parametrize(
    ("value", "directory", "siteurl"),
    [
        ("/images/%2e%2e/a.jpg", "", ""),
        ("//example.com/images/a.jpg", "", ""),
        ("//images/a.jpg", "", ""),
        ("/images/a%00.jpg", "", ""),
        ("https://other/images/x.jpg", "", ""),
        ("https://other/images/x.jpg", "", "https://example.com"),
        ("https://example.com.evil/images/x.jpg", "", "https://example.com"),
        ("https://example.com/images/x.jpg", "", "https://example.com/en"),
        ("https://example.com/en/../images/x.jpg", "", "https://example.com/en"),
        ("/images/x.jpg", "", "https://example.com/en"),
        ("/en/images/x.jpg", "", "https://example.com"),
        ("images/x.jpg", "posts", "https://example.com"),
        ("../images/x.jpg", "", "https://example.com"),
        ("../../images/x.jpg", "posts", "https://example.com"),
        ("data:image/png;base64,images/x.jpg", "", ""),
        ("http://[bad/images/x.jpg", "", ""),
        ("", "images", ""),
    ],
)
def test_paths(value: str, directory: str, siteurl: str) -> None:
    assert get_local_path(value, directory, siteurl) is None


def make_animated_png() -> bytes:
    # Noise keeps the file large: Pillow 11.3 ignores compress_level here.
    frames = [Image.effect_noise((200, 200), 50 + n).convert("RGB") for n in range(2)]
    buf = BytesIO()
    frames[0].save(
        buf, "PNG", save_all=True, append_images=frames[1:], compress_level=0
    )
    return buf.getvalue()


def make_16_bit_png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        size, checksum = len(data), zlib.crc32(kind + data)
        return struct.pack(">I", size) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", 100, 100, 16, 2, 0, 0, 0)
    rows = (b"\0" + b"\x12\x34" * 300) * 100
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 0))
        + chunk(b"IEND", b"")
    )


def make_cmyk_jpeg() -> bytes:
    buf = BytesIO()
    Image.effect_noise((900, 1200), 50).convert("CMYK").save(buf, "JPEG", quality=98)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("name", "make"),
    [
        ("frames.png", make_animated_png),
        ("deep.png", make_16_bit_png),
        ("cmyk.jpg", make_cmyk_jpeg),
    ],
)
def test_unsupported_images_stay_untouched(
    site: Fixture,
    caplog: pytest.LogCaptureFixture,
    name: str,
    make: Callable[[], bytes],
) -> None:
    data = make()
    assert len(data) > DEFAULTS["min_bytes"]
    add_image(site, name, data)
    html = build(site, f'<article><img src="/images/{name}"></article>')
    assert (site.output / "images" / name).read_bytes() == data
    assert "<picture>" not in html
    assert not caplog.records


def test_small_image_stays_untouched(site: Fixture) -> None:
    buf = BytesIO()
    Image.new("RGB", (24, 24), "blue").save(buf, "JPEG", quality=100)
    add_image(site, "tiny.jpg", buf.getvalue())
    finalize(site.app)
    assert (site.output / "images/tiny.jpg").read_bytes() == buf.getvalue()


def test_mpo_uses_the_primary_view(site: Fixture) -> None:
    buf = BytesIO()
    Image.effect_noise((900, 1200), 50).convert("RGB").save(
        buf,
        "MPO",
        quality=98,
        save_all=True,
        append_images=[Image.new("RGB", (300, 200), "red")],
    )
    add_image(site, "stereo.jpg", buf.getvalue())
    html = build(site, '<article><img src="/images/stereo.jpg"></article>')
    with Image.open(site.output / "images/stereo.jpg") as image:
        assert (image.format, image.size) == ("JPEG", (600, 800))
    assert "stereo.jpg.600.webp 600w" in html


@pytest.mark.parametrize("static_path", ["images", "images/"])
def test_pelican_signal(site: Fixture, static_path: str) -> None:
    from pelican.settings import read_settings

    from pelican import Pelican

    src, root, app = site
    conf = read_settings(
        override={
            **app.settings,
            "STATIC_PATHS": [static_path],
            "PLUGINS": ["pelican.plugins.image_optimizer"],
            "ARTICLE_PATHS": [],
            "PAGE_PATHS": [],
            "DELETE_OUTPUT_DIRECTORY": True,
            "DIRECT_TEMPLATES": [],
        }
    )
    Pelican(conf).run()
    assert (root / "images/test one.jpg").stat().st_size < (
        src / "images/test one.jpg"
    ).stat().st_size


def make_jpeg(**options: object) -> bytes:
    buf = BytesIO()
    Image.effect_noise((900, 1200), 50).convert("RGB").save(
        buf, "JPEG", **{"quality": 98, **options}
    )
    return buf.getvalue()


def add_image(site: Fixture, name: str, data: bytes) -> None:
    for base in (site.content, site.output):
        (base / "images" / name).write_bytes(data)


def build(
    site: Fixture,
    html: str,
    page: str = "index.html",
    **options: Unpack[OptimizerSettings],
) -> str:
    path = site.output / page
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(html.encode())
    site.app.settings["IMAGE_OPTIMIZER"].update(options)
    finalize(site.app)
    return path.read_bytes().decode()


@pytest.mark.parametrize("enabled", [True, False])
def test_hard_linked_page_keeps_content_intact(site: Fixture, enabled: bool) -> None:
    original = site.content / "static.html"
    original.write_text('<article><img src="/images/test%20one.jpg"></article>')
    before = original.read_bytes()
    os.link(original, site.output / "static.html")
    site.app.settings["IMAGE_OPTIMIZER"]["enabled"] = enabled
    finalize(site.app)
    assert original.read_bytes() == before
    assert "loading=" in (site.output / "static.html").read_text()


def test_broken_exif_only_skips_that_photo(
    site: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "maker"
    exif[ExifTags.Base.Orientation] = 6
    # Pixels still decode, but exif_transpose cannot serialize a textual ImageWidth.
    broken = make_jpeg(exif=exif).replace(b"\x01\x0f\x00\x02", b"\x01\x00\x00\x02", 1)
    add_image(site, "broken.jpg", broken)
    html = build(
        site,
        '<article><img src="/images/broken.jpg"><img src="/images/test%20one.jpg"></article>',
    )
    assert (site.output / "images/broken.jpg").read_bytes() == broken
    assert "images/broken.jpg: error: " in caplog.text
    assert "broken.jpg.800.webp" not in html
    assert "test%20one.jpg.800.webp" in html


INSERTED = re.compile(
    r"<picture>(?:<source [^>]*>)+|</picture>"
    r'|(?<=<img)(?: (?:loading|decoding|width|height)="[^"]*")+',
    re.IGNORECASE,
)


@pytest.mark.parametrize(
    "html",
    [
        pytest.param(
            '<p>one<p>two<div/><a href="?a=1&copy=2" id=x id=y>x</a>'
            '<article><img src="/images/test%20one.jpg"></article>',
            id="tag-soup",
        ),
        pytest.param(
            "\ufeff<!doctype html>\r\n<p>中文 😀\r\n<article>圖：\r\n文字"
            "<img src='/images/test%20one.jpg' alt='圖 > \"一\"'\r\n>後面\r\n</article>\r\n",
            id="cjk-crlf",
        ),
        pytest.param(
            "<ARTICLE><IMG SRC=/images/test%20one.jpg ALT=it's /><br/>"
            '<Img title="a>b" src="/images/test%20one.jpg"/></ARTICLE>\r',
            id="case-and-self-closing",
        ),
    ],
)
def test_page_changes_only_around_images(site: Fixture, html: str) -> None:
    result = build(site, html)
    assert result.count("<picture>") == html.lower().count("<img")
    assert INSERTED.sub("", result) == html


@pytest.mark.parametrize(
    ("siteurl", "page", "prefix"),
    [
        ("https://example.com", "index.html", "/images/"),
        ("https://example.com", "index.html", "https://example.com/images/"),
        ("https://example.com/blog", "a.html", "https://example.com/blog/images/"),
        ("https://example.com/blog", "a.html", "/blog/images/"),
        ("https://example.com", "en/a.html", "https://example.com/images/"),
        ("https://example.com", "index.html", "./images/"),
        ("https://example.com", "index.html", "images/"),
        ("https://example.com", "posts/2025/a.html", "../../images/"),
    ],
)
def test_supported_urls_keep_their_prefix(
    site: Fixture, siteurl: str, page: str, prefix: str
) -> None:
    site.app.settings["SITEURL"] = siteurl
    html = build(
        site, f'<article><img src="{prefix}test%20one.jpg?x=2#y"></article>', page
    )
    name = f"{prefix}test%20one.jpg"
    assert (
        f'srcset="{name}.320.webp 320w, {name}.640.webp 640w, {name}.800.webp 800w"'
        in html
    )
    assert f'src="{name}?x=2#y"' in html


PHOTO = '<img src="/images/test%20one.jpg">'


def get_srcsets(html: str) -> list[tuple[str, str]]:
    sources = BeautifulSoup(html, "html.parser").select("picture > source")
    return [(str(source["type"]), str(source["srcset"])) for source in sources]


def list_derivatives(site: Fixture) -> set[str]:
    originals = {p.name for p in (site.content / "images").iterdir()}
    return {p.name for p in (site.output / "images").iterdir()} - originals


@pytest.mark.parametrize(
    ("html", "options"),
    [
        pytest.param(PHOTO, {}, id="outside-selector"),
        pytest.param(f"<article>{PHOTO}</article>", {"markup": False}, id="no-markup"),
        pytest.param(
            f"<article>{PHOTO.replace('<img', '<img data-no-optimize')}</article>",
            {},
            id="opted-out",
        ),
        pytest.param(
            f"<article><picture>{PHOTO}</picture></article>", {}, id="in-picture"
        ),
        pytest.param(
            f"<article>{PHOTO.replace('<img', '<img srcset=x.jpg')}</article>",
            {},
            id="own-srcset",
        ),
        pytest.param(f"<article><!-- {PHOTO} --></article>", {}, id="comment"),
    ],
)
def test_derivatives_only_for_wrapped_images(
    site: Fixture, html: str, options: OptimizerSettings
) -> None:
    (site.output / "index.html").unlink()
    result = build(site, html, "page.html", **options)
    assert result.count("<picture>") == html.count("<picture>")
    assert list_derivatives(site) == set()


@pytest.mark.parametrize(
    "html",
    [
        f"<div class=post-content>{PHOTO}</div>",
        '<div class="a post-content"><img src=/images/test%20one.jpg></div>',
        '<div class="post-content"><img src="/images/test one.jpg"></div>',
    ],
)
def test_article_selector(site: Fixture, html: str) -> None:
    result = build(site, html, selector=".post-content img")
    url = "/images/test%20one.jpg"
    assert get_srcsets(result) == [
        (
            "image/webp",
            f"{url}.320.webp 320w, {url}.640.webp 640w, {url}.800.webp 800w",
        )
    ]


@pytest.mark.parametrize(
    ("attributes", "absent"),
    [
        ('loading=""', "lazy"),
        ("loading", "lazy"),
        ('LOADING="eager"', "lazy"),
        ('fetchpriority="high"', "lazy"),
        ('width=""', "height"),
        ("width=300", "height"),
        ('decoding="sync"', "async"),
        ('data-x="loading"', "eager"),
    ],
)
def test_author_attributes_win(site: Fixture, attributes: str, absent: str) -> None:
    html = f'<article><img {attributes} src="/images/test%20one.jpg"></article>'
    result = build(site, html)
    assert f' {attributes} src="/images/test%20one.jpg">' in result
    assert absent not in result
    tag = result[result.index("<img") :].lower()
    for name in ("loading", "width", "decoding"):
        assert len(re.findall(rf"(?<!-)\b{name}\b(?!\")", tag)) <= 1


def test_inserted_values_are_escaped(site: Fixture) -> None:
    add_image(site, 'a&b".jpg', make_jpeg())
    src = "/images/a&amp;b&quot;.jpg"
    html = build(site, f"<article><img src='{src}'></article>", sizes='"><b>&')
    assert f'srcset="{src}.320.webp 320w, ' in html
    assert 'sizes="&quot;&gt;&lt;b&gt;&amp;"' in html


def test_non_utf8_page_is_skipped(
    site: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    legacy = site.output / "legacy.html"
    data = f"<article>caf\xe9{PHOTO}</article>".encode("latin-1")
    legacy.write_bytes(data)
    assert "<picture>" in build(site, f"<article>{PHOTO}</article>")
    assert legacy.read_bytes() == data
    assert "legacy.html" in caplog.text


def test_rejected_page_is_skipped(
    site: Fixture, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Python 3.12.0 rejects unknown marked sections that later versions accept."""

    def parse(html: str, parser: str, on_duplicate_attribute: str) -> BeautifulSoup:
        if "<![foo x]>" in html:
            raise ParserRejectedMarkup("unknown status keyword")
        return BeautifulSoup(
            html, parser, on_duplicate_attribute=on_duplicate_attribute
        )

    monkeypatch.setattr(image_optimizer, "BeautifulSoup", parse)
    rejected = site.output / "rejected.html"
    data = f"<article><![foo x]>{PHOTO}</article>".encode()
    rejected.write_bytes(data)
    assert "<picture>" in build(site, f"<article>{PHOTO}</article>")
    assert rejected.read_bytes() == data
    assert "rejected.html: unknown status keyword" in caplog.text


def test_overlapping_tags_are_not_repeated(site: Fixture) -> None:
    html = f'<article><img =">{PHOTO}</article>'
    assert INSERTED.sub("", build(site, html)) == html
    assert list_derivatives(site) == set()


def test_page_alias_is_rewritten_once(site: Fixture) -> None:
    alias = site.output / "alias.html"
    alias.symlink_to(site.output / "index.html")
    html = build(site, f"<article>{PHOTO}</article>")
    assert alias.is_symlink()
    assert html.count("<picture>") == 1


def test_language_subsite_then_main_site(site: Fixture) -> None:
    """A subsite with its own images is finalized first, then again with the parent."""
    subsite = Fixture(site.content, site.output / "en", FakeApp(site.app.settings))
    copytree(site.content / "images", subsite.output / "images")
    urls = [
        "https://example.com/en/images/test%20one.jpg",
        "https://example.com/images/test%20one.jpg",
        "/en/images/test%20one.jpg",
        "/images/test%20one.jpg",
        "../images/test%20one.jpg",
        "./images/test%20one.jpg",
    ]
    page = subsite.output / "index.html"
    page.write_text(
        "<article>" + "".join(f'<img src="{url}">' for url in urls) + "</article>"
    )
    settings = site.app.settings
    for output, siteurl in (
        (subsite.output, "https://example.com/en"),
        (site.output, "https://example.com"),
    ):
        finalize(FakeApp({**settings, "OUTPUT_PATH": str(output), "SITEURL": siteurl}))
    html = page.read_text()
    srcsets = [srcset for _, srcset in get_srcsets(html)]
    assert [srcset.split(" ")[0] for srcset in srcsets] == [
        f"{url}.320.webp" for url in urls
    ]
    assert html.count("<picture>") == html.count("loading=") == len(urls)
    for srcset in srcsets:
        for candidate in srcset.split(", "):
            url = unquote(candidate.split(" ")[0]).removeprefix("https://example.com")
            base = site.output if url.startswith("/") else subsite.output
            assert (base / url.removeprefix("/")).is_file()


@pytest.mark.parametrize(
    ("widths", "expected"),
    [((320,), [320, 800]), ((), [800]), ((640, 800, 1280), [640, 800])],
)
def test_srcset_reaches_the_full_width(
    site: Fixture, widths: tuple[int, ...], expected: list[int]
) -> None:
    html = build(site, f"<article>{PHOTO}</article>", widths=widths)
    ((_, srcset),) = get_srcsets(html)
    assert [int(size) for size in re.findall(r" (\d+)w", srcset)] == expected


@pytest.mark.parametrize(("width", "expected"), [(640, [320, 800]), (800, [])])
def test_own_file_is_not_replaced_by_a_derivative(
    site: Fixture, width: int, expected: list[int]
) -> None:
    """Without the full width, offering only smaller ones would blur large screens."""
    name = f"test one.jpg.{width}.webp"
    add_image(site, name, b"mine")
    html = build(site, f"<article>{PHOTO}</article>")
    assert (site.output / "images" / name).read_bytes() == b"mine"
    assert [int(size) for size in re.findall(r" (\d+)w", html)] == expected


def test_formats_keep_their_order(site: Fixture) -> None:
    html = build(site, f"<article>{PHOTO}</article>", formats=("avif", "webp"))
    assert [kind for kind, _ in get_srcsets(html)] == ["image/avif", "image/webp"]
    with Image.open(site.output / "images/test one.jpg.320.avif") as image:
        assert (image.format, image.size) == ("AVIF", (320, 240))


@pytest.mark.parametrize(
    ("options", "setting"),
    [
        ({"formats": ("webp", "avif")}, "IMAGE_OPTIMIZER['formats']"),
        (
            {"overrides": {"images/*": {"formats": ["avif"]}}},
            "IMAGE_OPTIMIZER['overrides']['images/*']['formats']",
        ),
    ],
)
def test_missing_avif_encoder_stops_before_any_change(
    site: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    options: OptimizerSettings,
    setting: str,
) -> None:
    monkeypatch.setattr(features, "check", lambda feature: False)
    before = {p: p.read_bytes() for p in site.output.rglob("*") if p.is_file()}
    site.app.settings["IMAGE_OPTIMIZER"].update(options)
    message = f"no AVIF encoder. Remove 'avif' from {setting}"
    with pytest.raises(ValueError, match=re.escape(message)):
        finalize(site.app)
    assert before == {p: p.read_bytes() for p in site.output.rglob("*") if p.is_file()}
    site.app.settings["IMAGE_OPTIMIZER"]["enabled"] = False
    finalize(site.app)
    assert 'loading="lazy"' in (site.output / "index.html").read_text()


def test_failed_encoding_leaves_no_derivatives(
    site: Fixture, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    save = Image.Image.save

    def fail_on_avif(
        image: Image.Image, target: BytesIO, kind: str, **options: object
    ) -> None:
        if kind == "AVIF":
            raise RuntimeError("encoder crashed")
        save(image, target, kind, **options)

    monkeypatch.setattr(Image.Image, "save", fail_on_avif)
    html = build(site, f"<article>{PHOTO}</article>", formats=("webp", "avif"))
    assert "<picture>" not in html
    assert list_derivatives(site) == set()
    assert "images/test one.jpg: RuntimeError: encoder crashed" in caplog.text


@pytest.mark.parametrize("operation", ["write_bytes", "replace"])
def test_failed_write_cleans_up(
    site: Fixture, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    calls = 0
    original = getattr(Path, operation)

    def fail_on_second_image(path: Path, argument: object) -> object:
        nonlocal calls
        if path.parent == (site.output / "images").resolve():
            calls += 1
            if calls == 2:
                raise OSError(ENOSPC, "No space left on device")
        return original(path, argument)

    monkeypatch.setattr(Path, operation, fail_on_second_image)
    html = build(site, f"<article>{PHOTO}</article>", exclude=["images/*.png"])
    assert calls == 2
    assert "<picture>" not in html
    assert list_derivatives(site) == set()
    name = "images/test one.jpg"
    assert (site.output / name).read_bytes() == (site.content / name).read_bytes()


def test_unwritable_cache_warns_once(
    site: Fixture, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "file").write_bytes(b"")
    html = build(site, f"<article>{PHOTO}</article>", cache_dir=tmp_path / "file/cache")
    assert "<picture>" in html
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "Cannot write image cache" in caplog.text


def test_reencoded_jpeg_drops_metadata(site: Fixture) -> None:
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "secret-exif"
    data = make_jpeg(exif=exif, comment=b"secret-comment")
    assert data.count(b"secret-") == 2
    add_image(site, "private.jpg", data)
    finalize(site.app)
    result = (site.output / "images/private.jpg").read_bytes()
    assert len(result) < len(data)
    assert b"secret-" not in result


def test_stats_name_every_outcome(
    site: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_image(site, "bad.jpg", b"x" * 40000)
    add_image(site, "tiny.jpg", b"x")
    (site.output / "images/extra.jpg").write_bytes(b"x")
    build(site, f"<article>{PHOTO}</article>", exclude=["images/*.png"])
    output = capsys.readouterr().out
    assert (
        "5 files (1 optimized, 1 unchanged, 1 excluded, 1 not from content, 1 failed)"
        in output
    )
    assert re.search(
        r"; \d+ bytes in, \d+ bytes out, \d+ bytes of derivatives; "
        r"0 cache hits, 4 misses; \d+\.\d\d s$",
        output.strip(),
    )


GLOBAL = "IMAGE_OPTIMIZER"
OVERRIDE = "IMAGE_OPTIMIZER['overrides']['images/*']"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"jpeg_qualty": 80}, f"{GLOBAL}['jpeg_qualty'] = 80: expected one of"),
        ({"enabled": "no"}, f"{GLOBAL}['enabled'] = 'no': expected True or False"),
        ({"exclude": "images/*"}, f"{GLOBAL}['exclude'] = 'images/*': expected a list"),
        ({"formats": "webp"}, f"{GLOBAL}['formats'] = 'webp': expected a list"),
        ({"formats": ["jpg"]}, f"{GLOBAL}['formats'] = ['jpg']: expected a list"),
        ({"widths": "640"}, f"{GLOBAL}['widths'] = '640': expected a list"),
        ({"widths": [0]}, f"{GLOBAL}['widths'] = [0]: expected a list"),
        ({"widths": [True]}, f"{GLOBAL}['widths'] = [True]: expected a list"),
        ({"max_size": 0}, f"{GLOBAL}['max_size'] = 0: expected an integer"),
        ({"max_size": True}, f"{GLOBAL}['max_size'] = True: expected an integer"),
        ({"max_size": 8.5}, f"{GLOBAL}['max_size'] = 8.5: expected an integer"),
        ({"workers": 0}, f"{GLOBAL}['workers'] = 0: expected an integer"),
        ({"min_bytes": -1}, f"{GLOBAL}['min_bytes'] = -1: expected an integer"),
        ({"jpeg_quality": 101}, f"{GLOBAL}['jpeg_quality'] = 101: expected an integer"),
        ({"webp_quality": -1}, f"{GLOBAL}['webp_quality'] = -1: expected an integer"),
        ({"avif_quality": 101}, f"{GLOBAL}['avif_quality'] = 101: expected an integer"),
        ({"selector": "article >>"}, f"{GLOBAL}['selector'] = 'article >>': expected"),
        ({"overrides": ["x"]}, f"{GLOBAL}['overrides'] = ['x']: expected a mapping"),
        ({"overrides": {"images/*": {"max_size": 0}}}, f"{OVERRIDE}['max_size'] = 0"),
        (
            {"overrides": {"images/*": {"widths": None}}},
            f"{OVERRIDE}['widths'] = None",
        ),
        (
            {"overrides": {"images/*": {"enabled": False}}},
            f"{OVERRIDE}['enabled'] = False: expected one of",
        ),
        (
            {"overrides": {"images/*": {"cache_dir": None}}},
            f"{OVERRIDE}['cache_dir'] = None: expected one of",
        ),
    ],
)
def test_invalid_settings_stop_before_any_change(
    site: Fixture, options: Mapping[str, object], message: str
) -> None:
    before = {p: p.read_bytes() for p in site.output.rglob("*") if p.is_file()}
    invalid = {**site.app.settings["IMAGE_OPTIMIZER"], **options}
    site.app.settings["IMAGE_OPTIMIZER"] = cast(OptimizerSettings, invalid)
    with pytest.raises(ValueError, match=re.escape(message)):
        finalize(site.app)
    config = cast(OptimizerConfig, {**DEFAULTS, **invalid})
    with pytest.raises(ValueError, match=re.escape(message)):
        optimize(site.content, site.output, config, set())
    assert before == {p: p.read_bytes() for p in site.output.rglob("*") if p.is_file()}


def test_boundary_settings_are_valid(site: Fixture) -> None:
    html = build(
        site,
        f"<article>{PHOTO}</article>",
        widths=(),
        formats=(),
        exclude=(),
        max_size=1,
        workers=1,
        min_bytes=0,
        jpeg_quality=0,
        webp_quality=100,
        avif_quality=100,
        cache_dir=None,
    )
    assert "<picture>" not in html
    with Image.open(site.output / "images/test one.jpg") as image:
        assert image.size == (1, 1)


def test_every_setting_has_a_rule() -> None:
    assert settings.RULES.keys() == OptimizerSettings.__annotations__.keys()
    assert settings.RULES.keys() == DEFAULTS.keys()


@pytest.mark.parametrize("nested", ["", "images"])
def test_output_must_be_separate(site: Fixture, nested: str) -> None:
    with pytest.raises(ValueError, match="Separate Pelican output"):
        optimize(site.content, site.content / nested, DEFAULTS, set())


# The installed copy would shadow the archive, so drop it from the search path.
RUN_WITHOUT_INSTALLED_PLUGIN = """
import sys
sys.path.remove(sys.argv.pop(1))
from pelican import main
main(sys.argv[1:])
"""


def test_loads_from_wheel_in_plugin_paths(site: Fixture, tmp_path: Path) -> None:
    package = Path(image_optimizer.__file__).parent
    source_root = package.parents[2]
    wheel = tmp_path / "plugin.whl"
    with ZipFile(wheel, "w") as archive:
        for file in package.glob("*.py"):
            archive.write(file, file.relative_to(source_root))
    (site.content / "post.html").write_text(
        '<html><head><title>Post</title><meta name="date" content="2025-01-01"></head>'
        '<body><img src="{static}/images/test one.jpg"></body></html>'
    )
    config = tmp_path / "pelicanconf.py"
    config.write_text(
        f"PLUGIN_PATHS = [{str(wheel / 'pelican/plugins')!r}]\n"
        "PLUGINS = ['image_optimizer']\n"
        "SITEURL = 'https://example.com'\n"
        "TIMEZONE = 'UTC'\n"
        "IMAGE_OPTIMIZER = {'enabled': True, 'cache_dir': None}\n"
    )
    command = [sys.executable, "-c", RUN_WITHOUT_INSTALLED_PLUGIN, str(source_root)]
    arguments = [str(site.content), "-o", str(site.output), "-s", str(config)]
    process = subprocess.run(
        [*command, *arguments], capture_output=True, text=True, cwd=tmp_path
    )
    assert process.returncode == 0, process.stderr
    assert "Cannot load plugin" not in process.stdout + process.stderr
    assert (
        "https://example.com/images/test%20one.jpg.1200.webp 1200w"
        in (site.output / "post.html").read_text()
    )


def test_resolve_options() -> None:
    config: OptimizerConfig = {
        **DEFAULTS,
        "exclude": ["images/original/*"],
        "overrides": {
            "images/*": {"jpeg_quality": 91},
            "images/preview/*": {"jpeg_quality": 72},
        },
    }
    assert resolve_options("images/original/a.jpg", config) is None
    resolved = resolve_options("images/preview/a.jpg", config)
    assert resolved is not None and resolved["jpeg_quality"] == 72
    assert config["jpeg_quality"] == DEFAULTS["jpeg_quality"]
