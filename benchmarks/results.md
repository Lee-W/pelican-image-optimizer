# Image optimization benchmark

Local runs on Apple Silicon with Python 3.14, Pillow, Pelican, and Pagefind.
Times are individual observations, not statistical estimates. No files were
deployed. The two sites share the same Attila article layout. The originals
in content/images were left intact.

All measurements used version 0.1.0. Version 0.2.0 also handles absolute and
relative image URLs and always adds the full width, so its derivative counts,
sizes and times can differ.

## Encoder selection

Run `uv run python benchmarks/compare.py /path/to/main-blog/content`.
The sample comprises ten JPEGs (17,826,708 bytes) spaced by file size.
All modes include a JPEG fallback of 4,158,406 bytes in total. Encoder
qualities were JPEG 85, WebP 82 and AVIF 65. The quality settings are
not visually calibrated between formats.

| Mode | Derivative bytes | Seconds | Cache hits / misses |
| --- | ---: | ---: | ---: |
| JPEG serial | 0 | 2.23 | 0 / 10 |
| WebP serial | 4,673,402 | 9.58 | 0 / 39 |
| AVIF serial | 3,738,420 | 24.27 | 0 / 39 |
| WebP four workers | 4,673,402 | 3.10 | 0 / 39 |
| Same run with cache | 4,673,402 | 0.02 | 39 / 0 |
| One more photo | 5,073,120 | 0.86 | 39 / 4 |

WebP is enabled by default because serial AVIF took 2.5 times as long
for about 20% fewer derivative bytes in this sample. The cache avoids
encoding unchanged renditions. Each run still reads and hashes the source
files and writes output files.

## Full production builds

For a comparable baseline use the production configuration with
`IMAGE_OPTIMIZER["enabled"] = False`, then run the regular production
configuration. Both runs include link corrections and Pagefind. Use
pymdown-extensions 13.1.2 for both. Version 14 failed to render articles
with code blocks under Pelican 4.12's Pygments constraint.

An earlier cold build measured the encoder stage at 67.83 s (main)
and 272.10 s (entertainment). These measurements included other concurrent
local work. Complete cold builds took 106.65 s and 326.82 s respectively.

The following warm runs used the exact bundled wheel with no separately
installed optimizer. Times include static copying and page generation.
Output totals include themes, Pagefind, feeds and any non-image files.
The images column counts everything under output/images, including WebP
variants and unchanged assets. Units are decimal MB.

| Site / build | Time (s) | Peak RSS (MB) | Output (MB) | Images (MB) | All files | HTML pages |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| main / reference | 36.35 | 1393 | 712.92 | 621.96 | 1875 | 713 |
| main / optimized | 38.99 | 1460 | 384.59 | 293.48 | 2988 | 713 |
| ent / reference | 45.07 | 719 | 6406.50 | 5481.87 | 3829 | 526 |
| ent / optimized | 50.67 | 973 | 2263.65 | 1338.65 | 6753 | 526 |

- main had 1113 distinct WebP sources. Cached image processing took 0.79 s.
- ent had 2924 distinct WebP sources. Cached image processing took 3.27 s.

Each site retained its full set of HTML paths and original image URLs.
Each referenced WebP was opened to check its width descriptor. The HEIF
file named tama-river.jpg was copied unchanged. It needs separate format
conversion for browsers without HEIF support. A very large source also
triggered a Pillow pixel-count warning. No safety limits were disabled.

## Offline browser sample

With Playwright and Chromium installed, run
`node benchmarks/page.cjs /path/to/output /posts/example/` before and after
enabling optimization. Two fresh desktop Chromium contexts used 390 and
1440 CSS pixels at device scale factor 1. The test fulfilled requests from
the local build and scrolled through all article images. The totals sum
requested local image file sizes including the cover. External resources,
connection overhead and CDN caches are excluded. LCP is a single local
observation before scrolling. It cannot predict production LCP.

| Article | Width | Original MB | Optimized MB | WebP requests | Original / optimized LCP (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Sony WH-1000XM6 | 390 | 96.99 | 2.70 | 12 | 184 / 92 |
| Sony WH-1000XM6 | 1440 | 96.99 | 4.54 | 12 | 256 / 68 |
| Autumn camping | 390 | 27.21 | 2.16 | 25 | 64 / 60 |
| Autumn camping | 1440 | 27.21 | 4.20 | 25 | 76 / 64 |

The browser baseline predates the Markdown compatibility fix. Both sample
articles rendered in both builds with the same article widths. Neither
sample had missing images or horizontal overflow. Tested article paths:

- /posts/random-thoughts/2025/06/sony-wh-1000-xm6-unboxing/
- /posts/travel/2023/02/2022-autumn-group-camping-rin-hbd/
