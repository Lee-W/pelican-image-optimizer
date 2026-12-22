// Usage: node page.cjs /path/to/output /posts/example/
// Requires Playwright and its Chromium binary. Serve only trusted local builds.
const { chromium } = require("playwright");
const fs = require("node:fs");
const path = require("node:path");

async function measure(browser, root, article, width) {
  const page = await browser.newPage({
    viewport: { width, height: 850 },
    serviceWorkers: "block",
  });
  let bytes = 0;
  const missing = [];
  const images = [];
  await page.addInitScript(() => {
    new PerformanceObserver(list => {
      window.lastLCP = list.getEntries().at(-1).startTime;
    }).observe({ type: "largest-contentful-paint", buffered: true });
  });
  await page.route("**/*", async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const suffix = pathname.endsWith("/") ? "index.html" : "";
    const file = path.resolve(root, "." + decodeURIComponent(pathname) + suffix);
    if (!file.startsWith(root + path.sep) ||
        !fs.statSync(file, { throwIfNoEntry: false })?.isFile() ||
        !fs.realpathSync(file).startsWith(root + path.sep)) {
      if (pathname.startsWith("/images/")) missing.push(pathname);
      return route.abort();
    }
    if (request.resourceType() === "image") {
      bytes += fs.statSync(file).size;
      images.push(pathname);
    }
    return route.fulfill({ path: file });
  });
  await page.goto(new URL(article, "https://test.local").href, { waitUntil: "networkidle" });
  const lcp = await page.evaluate(() => window.lastLCP);
  const photos = page.locator(".post-content img");
  await photos.first().scrollIntoViewIfNeeded();
  await page.waitForTimeout(300);
  for (const photo of await photos.all()) await photo.scrollIntoViewIfNeeded();
  await page.waitForLoadState("networkidle");
  await page.waitForTimeout(500);
  const layout = await page.evaluate(() => ({
    broken: [...document.querySelectorAll(".post-content img")].filter(el => !el.naturalWidth).length,
    overflow: document.body.scrollWidth > innerWidth,
  }));
  console.log({ width, bytes, lcp, webp: images.filter(url => url.endsWith(".webp")).length, missing, ...layout });
  await page.close();
}

async function main() {
  const root = fs.realpathSync(process.argv[2]);
  const browser = await chromium.launch();
  try {
    for (const width of [390, 1440]) {
      await measure(browser, root, process.argv[3], width);
    }
  } finally {
    await browser.close();
  }
}
main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
