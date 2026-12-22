from dataclasses import dataclass
from pathlib import Path
from shutil import copytree
from typing import Unpack

import pytest
from bs4 import BeautifulSoup
from PIL import Image

from pelican.plugins.image_optimizer import SiteSettings, finalize, get_local_path
from pelican.plugins.image_optimizer.optimizer import (
    ImageResult,
    optimize,
    resolve_options,
)
from pelican.plugins.image_optimizer.settings import (
    DEFAULTS,
    ImageOverrides,
    OptimizerConfig,
    OptimizerSettings,
)


@dataclass
class FakeApp:
    settings: SiteSettings


Fixture = tuple[Path, Path, FakeApp]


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
        STATIC_PATHS=["images"],
        IMAGE_OPTIMIZER=OptimizerSettings(
            enabled=True,
            max_size=800,
            widths=[320, 640, 1280],
            cache_dir=str(tmp_path / "cache"),
        ),
    )
    return src, root, FakeApp(settings)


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

    def run(**opts: Unpack[ImageOverrides]) -> ImageResult:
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


def test_exclusions(site: Fixture) -> None:
    src, root, app = site
    for base in (root, src):
        (base / "images/bad.jpg").write_bytes(b"x" * 40000)
        (base / "images/anim.png").write_bytes(b"bad")
    app.settings["IMAGE_OPTIMIZER"].update(
        {"exclude": ["images/test*.jpg"], "overrides": {"images/*.png": {"png": False}}}
    )
    finalize(app)
    for p in (src / "images").iterdir():
        assert p.read_bytes() == (root / "images" / p.name).read_bytes()


@pytest.mark.parametrize(
    "value",
    [
        "/images/%2e%2e/a.jpg",
        "//example.com/images/a.jpg",
        "/images/a%00.jpg",
        "https://other/images/x.jpg",
    ],
)
def test_paths(value: str) -> None:
    assert get_local_path(value) is None


def test_animated_and_small(site: Fixture) -> None:
    src, root, app = site
    path = src / "images/frames.png"
    Image.new("RGB", (150, 200), "blue").save(
        path,
        save_all=True,
        append_images=[Image.new("RGB", (150, 200), "red")],
        compress_level=0,
    )
    for name in ("frames.png", "tiny.jpg"):
        file = src / "images" / name
        if name == "tiny.jpg":
            Image.new("RGB", (24, 24), "blue").save(file)
        (root / "images" / name).write_bytes(file.read_bytes())
    finalize(app)
    for name in ("frames.png", "tiny.jpg"):
        assert (root / "images" / name).read_bytes() == (
            src / "images" / name
        ).read_bytes()


def test_pelican_signal(site: Fixture) -> None:
    from pelican.settings import read_settings

    from pelican import Pelican

    src, root, app = site
    conf = read_settings(
        override={
            **app.settings,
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
