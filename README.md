# Pelican Image Optimizer

Add responsive images to existing Pelican articles without changing Markdown.
Install with `uv add /path/to/pelican-image-optimizer` or build a wheel with
`uv build --wheel` and install it with `uv add path/to/file.whl`.

In pelicanconf.py, include images in STATIC_PATHS and add
`"pelican.plugins.image_optimizer"` to PLUGINS.

```python
IMAGE_OPTIMIZER = {
    "selector": ".post-content img",
    "sizes": "(max-width: 868px) calc(100vw - 48px), 820px",
    "exclude": ["images/originals/*"],
    "overrides": {"images/portfolio/*": {"jpeg_quality": 92}},
}
```

In publishconf.py, after importing the development settings, use a clean
output directory so previously generated variants disappear.

```python
DELETE_OUTPUT_DIRECTORY = True
IMAGE_OPTIMIZER = {**IMAGE_OPTIMIZER, "enabled": True}
```

The finalized hook processes the shared output tree once, including language
subdirectories. Use a separate output tree from the content directory.
Files must map directly from content/images to output/images. Article markup
supports root-relative /images/ URLs. External images only get loading and
decoding hints. Existing picture elements, srcset, explicit dimensions and
loading preferences take precedence. Add data-no-optimize to an img to skip
markup. To preserve the file itself use exclude (case-sensitive shell globs
relative to content, with * matching slashes). Later matching overrides win.

## Defaults

| Setting | Default | Purpose |
| --- | --- | --- |
| enabled | False | Enable production encoding |
| markup | True | Process HTML and discover candidate images |
| selector, sizes | article img, 100vw | Adapt these to your theme |
| lazy, decoding, dimensions | True | Independent markup switches |
| jpeg, png | True | Enable processing by format |
| max_size, jpeg_quality | 1920, 85 | JPEG long edge and quality |
| min_bytes | 32768 | Skip files smaller than this threshold |
| formats | ("webp",) | Ordered JPEG derivatives, e.g. ("avif", "webp") or () |
| widths | (640, 1280, 1920) | Candidate widths capped at the displayed image resolution |
| webp_quality, avif_quality | 82, 65 | Tune each encoder separately |
| cache_dir | .cache/image-optimizer | Set to None to disable |
| workers, stats | 4, True | Thread pool size and build summary |

Only smaller fallbacks replace static copies. JPEG outputs use the primary
view of MPO photos, apply EXIF orientation, retain ICC profiles and drop
ancillary metadata on re-encoding. Original files and skipped images can
still contain metadata. Standard 8-bit PNGs are losslessly recompressed.
Animation, high-bit-depth PNG, CMYK JPEG, HEIC and SVG are left alone.
A failed decode logs a warning. Small files are skipped even at high resolution.
Keep the cache outside the published directory. Cache entries are keyed by
source bytes and encoder settings. Only restore trusted caches. Delete the
directory to reclaim space. Generated filenames append .WIDTH.FORMAT to the
original name. Keep a clean output directory when changing settings.

## Development

- Run `uv run mypy`, `uv run pytest`, `uv run ruff check`, and `uv run ruff format --check`.
- Run `uv run python benchmarks/compare.py /path/to/blog/content` for a
  content-based sample of JPEG, WebP, AVIF, serial, parallel, warm and
  incremental runs. Use at least eleven JPEGs over 500 KB. Sizes are bytes.
- See [local benchmark notes](benchmarks/results.md) for the integration run.
