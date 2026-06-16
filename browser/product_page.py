from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from playwright.async_api import Page

from config import UPLOADS_DIR

logger = logging.getLogger(__name__)


def _extract_product_id(url: str) -> str | None:
    """Extract the numeric product id from a tiktok product view URL."""
    m = re.search(r"/view/product/(\d+)", url or "")
    return m.group(1) if m else None


def _resolve_product(short_url: str) -> tuple[str | None, str, str]:
    """Follow a vt.tiktok.com short link; return (product_id, product_name, full_url).

    The resolved redirect URL carries an `og_info` JSON param containing the
    product title — a reliable, CAPTCHA-free name source. The FULL resolved URL
    (with its checksum/og_info query params) also loads the product page WITHOUT
    triggering TikTok's bot-check, unlike the bare /view/product/<id> form.
    """
    import urllib.request
    import urllib.parse
    import json
    try:
        req = urllib.request.Request(
            short_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                              "AppleWebKit/537.36"})
        resp = urllib.request.urlopen(req, timeout=20)
        final = resp.geturl()
        pid = _extract_product_id(final)
        name = ""
        m = re.search(r"og_info=([^&]+)", final)
        if m:
            try:
                og = json.loads(urllib.parse.unquote(m.group(1)))
                # The title encodes spaces as '+' within the og_info param.
                name = (og.get("title") or "").replace("+", " ").strip()
            except Exception:
                pass
        return pid, name, final
    except Exception as e:
        logger.warning("_resolve_product failed for %s: %s", short_url, e)
        return None, "", short_url


def _resolve_product_id(short_url: str) -> str | None:
    """Backward-compatible: return only the product id."""
    return _resolve_product(short_url)[0]


async def find_product_view_page(page: Page, product_id: str | None = None) -> Page | None:
    """Return a tiktok.com/view/product tab in the same context.

    If product_id is given, only return a tab whose URL matches that id (so we
    never read a stale tab left over from a different product).
    """
    for p in page.context.pages:
        u = p.url or ""
        if "view/product" not in u:
            continue
        if product_id and _extract_product_id(u) != product_id:
            continue
        return p
    return None


async def read_product_name(page: Page) -> str:
    """Read the product title (H1) from the product view page."""
    name = await page.evaluate(r"""() => {
        const h1 = document.querySelector('h1');
        if (h1 && (h1.innerText || '').trim()) return h1.innerText.trim();
        // Fallback: og title
        const og = document.querySelector('meta[property="og:title"]');
        if (og) return (og.getAttribute('content') || '').trim();
        return '';
    }""")
    logger.info("Product name: %s", name[:80])
    return name


async def expand_reviews(page: Page):
    """Click '查看更多' / '打开更多' to expand the customer reviews section."""
    clicked = await page.evaluate(r"""() => {
        const cands = [...document.querySelectorAll('button, [role="button"], div')]
            .filter(e => {
                const t = (e.innerText || '').trim();
                return (t === '查看更多' || t === '打开更多') && t.length < 8;
            });
        if (!cands.length) return false;
        // Prefer the one nearest the reviews/photos area
        cands[0].click();
        return true;
    }""")
    if clicked:
        logger.info("Clicked expand reviews")
        await asyncio.sleep(2)
    return clicked


async def scroll_reviews_into_view(page: Page, rounds: int = 14) -> int:
    """Scroll down the product page to lazy-load review photos.

    Review thumbnails only render once their section enters the viewport, and more
    load as you keep scrolling. We scroll toward the reviews area, then page down
    repeatedly until the unique review-photo count stops growing. Returns the final
    unique count.
    """
    # Jump to the reviews region first (label '客户评论' / '评价中的照片' / 'N 条全球评价').
    await page.evaluate(r"""() => {
        const el = [...document.querySelectorAll('*')].find(e => e.children.length === 0 &&
            /客户评论|评价中的照片|条全球评价|条评价/.test((e.innerText || '')));
        if (el) el.scrollIntoView({block: 'center'});
    }""")
    await asyncio.sleep(1.2)

    async def count() -> int:
        return await page.evaluate(r"""() => {
            const seen = new Set();
            for (const im of document.querySelectorAll('img')) {
                const s = im.src || '';
                if (s.includes('ibyteimg.com') && /crop-webp:\d+:\d+/.test(s)) seen.add(s.split('?')[0]);
            }
            return seen.size;
        }""")

    last = await count()
    stable = 0
    for _ in range(rounds):
        await page.evaluate("() => window.scrollBy(0, Math.round(window.innerHeight * 0.85))")
        await asyncio.sleep(0.7)
        n = await count()
        if n <= last:
            stable += 1
            if stable >= 3:  # no growth for 3 consecutive scrolls — done
                break
        else:
            stable = 0
        last = max(last, n)
    logger.info("scroll_reviews_into_view: %d unique review photos loaded", last)
    return last


def _to_origin_url(url: str) -> str:
    """Upgrade a cropped review-thumbnail URL to its uncropped origin variant.

    Thumbnails use `~tplv-<key>-crop-webp:300:300.webp`; the origin (full, uncropped)
    is `~tplv-<key>-origin-jpeg.jpeg`. The uncropped image avoids the center-crop
    cutting a hand off-frame, improving hand-holding detection. Falls back to the
    original URL on no match.
    """
    new = re.sub(r"~tplv-([a-z0-9]+)-crop-webp:\d+:\d+\.webp",
                 r"~tplv-\1-origin-jpeg.jpeg", url)
    return new if new != url else url


async def collect_review_photo_urls(page: Page) -> list[str]:
    """Collect unique review-photo URLs (the ibyteimg comment images, not avatars).

    Avatars are ~100px from tiktokcdn; review photos use the crop-webp template from
    ibyteimg. Returns each photo's UNCROPPED origin URL (better for hand detection),
    deduped by the image's base id so a thumbnail and its origin aren't double-counted.
    """
    urls = await page.evaluate(r"""() => {
        const imgs = [...document.querySelectorAll('img')].filter(im => {
            const s = im.src || '';
            // Review photos use the crop-webp template (any size). Product gallery
            // images use the origin/larger templates already and are excluded by
            // requiring the crop-webp marker.
            return s.includes('ibyteimg.com') && /crop-webp:\d+:\d+/.test(s);
        });
        const seen = new Set();
        const out = [];
        for (const im of imgs) {
            // Dedupe by the image id (the hash before the ~tplv marker).
            const base = (im.src || '').split('~tplv')[0];
            if (seen.has(base)) continue;
            seen.add(base);
            out.push(im.src);
        }
        return out;
    }""")
    origins = [_to_origin_url(u) for u in urls]
    logger.info("Collected %d review photo URLs", len(origins))
    return origins


async def click_plus_overlays(page: Page) -> int:
    """Click '+N' overlays to reveal additional review photos. Returns clicks made."""
    n = await page.evaluate(r"""() => {
        const plus = [...document.querySelectorAll('*')].filter(
            e => e.children.length === 0 && /^\+\d+$/.test((e.innerText || '').trim())
        );
        let clicked = 0;
        for (const el of plus) {
            let p = el;
            for (let i = 0; i < 4; i++) {
                if (!p.parentElement) break;
                if (getComputedStyle(p).cursor === 'pointer' || p.tagName === 'BUTTON') break;
                p = p.parentElement;
            }
            try { p.click(); clicked++; } catch (e) {}
        }
        return clicked;
    }""")
    if n:
        logger.info("Clicked %d '+N' overlays", n)
        await asyncio.sleep(2)
    return n


async def select_review_images(page: Page, want: int = 3, on_progress=None,
                                concurrency: int = 12) -> list[str]:
    """Download + classify review photos; return up to `want` local paths that show
    a hand holding the product and no face.

    Classifies candidates concurrently (download + Gemini call are both blocking, so
    they run in threads under a semaphore). Picks the first `want` qualifying photos
    in page order. If round 1 yields fewer than `want`, expands '+N' galleries and
    classifies the newly-revealed photos too.
    """
    from services.vision_filter import download_public_image, classify_image

    async def progress(msg: str):
        if on_progress:
            await on_progress(msg)

    classified_urls: set[str] = set()
    sem = asyncio.Semaphore(concurrency)

    async def classify_one(idx: int, url: str) -> dict:
        """Download + classify a single URL in worker threads. Returns dict with
        idx, path, qualified. Cleans up its file if not qualified."""
        async with sem:
            path = await asyncio.to_thread(download_public_image, url, UPLOADS_DIR)
            if not path:
                return {"idx": idx, "path": None, "qualified": False}
            try:
                ext = Path(path).suffix[1:].lower()
                mime = {"webp": "image/webp", "jpg": "image/jpeg",
                        "jpeg": "image/jpeg", "png": "image/png"}.get(ext, "image/webp")
                img = Path(path).read_bytes()
                result = await asyncio.to_thread(classify_image, img, mime)
                qualified = bool(result.get("qualified"))
                if not qualified:
                    Path(path).unlink(missing_ok=True)
                return {"idx": idx, "path": path, "qualified": qualified}
            except Exception as e:
                logger.warning("classify review photo failed: %s", e)
                Path(path).unlink(missing_ok=True)
                return {"idx": idx, "path": None, "qualified": False}

    async def classify_batch(urls: list[str]) -> list[dict]:
        tasks = []
        for i, url in enumerate(urls):
            base = url.split("?")[0]
            if base in classified_urls:
                continue
            classified_urls.add(base)
            tasks.append(classify_one(i, url))
        if not tasks:
            return []
        return await asyncio.gather(*tasks)

    def pick(results: list[dict]) -> list[str]:
        """First `want` qualified paths in original page order."""
        ok = [r for r in results if r.get("qualified") and r.get("path")]
        ok.sort(key=lambda r: r["idx"])
        return [r["path"] for r in ok]

    # Round 1: scroll to lazy-load review photos, then classify in parallel.
    await progress("加载评论图片...")
    await scroll_reviews_into_view(page)
    urls = await collect_review_photo_urls(page)
    await progress(f"并发识别评论图（{len(urls)} 张候选）...")
    results = await classify_batch(urls)
    selected = pick(results)

    # Round 2: if not enough, expand reviews + open '+N' galleries + scroll again,
    # then classify the newly-revealed photos.
    if len(selected) < want:
        await expand_reviews(page)
        await click_plus_overlays(page)
        await scroll_reviews_into_view(page)
        await asyncio.sleep(1)
        more_urls = await collect_review_photo_urls(page)
        new_urls = [u for u in more_urls if u.split("?")[0] not in classified_urls]
        if new_urls:
            await progress(f"展开后新增 {len(new_urls)} 张候选，继续识别...")
            results += await classify_batch(new_urls)
            selected = pick(results)

    # Keep only the first `want`; delete any extra qualified files we won't use.
    keep = selected[:want]
    for p in selected[want:]:
        Path(p).unlink(missing_ok=True)

    logger.info("select_review_images: selected %d qualifying photos", len(keep))
    if not keep:
        await progress("未找到符合条件（手持商品+无人脸）的评论图")
    else:
        await progress(f"已选中合格评论图 {len(keep)}/{want}")
    return keep


async def scrape_product_page(page: Page, product_url: str, want_reviews: int = 3,
                              on_progress=None) -> dict:
    """Resolve the product URL, get its name, and select qualifying review photos.

    Product name comes from the resolved redirect's og_info (reliable, no bot-check).
    Review photos require the product view page, which shows a "Security Check"
    CAPTCHA when freshly navigated in a new tab — so we only use a product view tab
    that already exists and is matched by id (e.g. one opened by the import flow).

    Returns {"product_name": str, "review_image_paths": [..]}.
    """
    async def progress(msg: str):
        if on_progress:
            await on_progress(msg)

    # Resolve short link → (id, name, full_url) in one server-side request.
    product_id, product_name, full_url = await asyncio.to_thread(_resolve_product, product_url)
    logger.info("scrape_product_page: product_id=%s name=%r", product_id, product_name[:50])

    review_paths: list[str] = []

    # Reuse a matching, non-blocked product-view tab if one is already open.
    view = await find_product_view_page(page, product_id)
    if view is not None and await _is_security_check(view):
        # Stale/blocked — close it and re-open via the full share URL.
        try:
            await view.close()
        except Exception:
            pass
        view = None

    if view is None:
        await progress("打开商品详情页...")
        # Navigate the FULL resolved URL (with query params) — this avoids the
        # bot-check that a bare /view/product/<id> navigation triggers.
        view = await page.context.new_page()
        try:
            await view.goto(full_url, wait_until="domcontentloaded", timeout=40000)
        except Exception as e:
            logger.warning("scrape_product_page: navigation failed: %s", e)
        await asyncio.sleep(5)
    else:
        try:
            await view.bring_to_front()
        except Exception:
            pass

    # If still blocked by a security check, skip reviews (name already from og_info).
    if await _is_security_check(view):
        logger.warning("Product view shows Security Check; skipping review photos")
        await progress("商品详情页触发安全验证，跳过评论图抓取")
    else:
        if not product_name:
            product_name = await read_product_name(view)
        review_paths = await select_review_images(
            view, want=want_reviews, on_progress=on_progress)

    return {"product_name": product_name, "review_image_paths": review_paths}


async def _is_security_check(page: Page) -> bool:
    """Detect TikTok's bot-check / captcha interstitial."""
    try:
        if "Security Check" in (await page.title() or ""):
            return True
        return await page.evaluate(r"""() => {
            const t = (document.body.innerText || '').slice(0, 300);
            return /Verify to continue|Drag the puzzle|Security Check|拖动|验证/i.test(t);
        }""")
    except Exception:
        return False


