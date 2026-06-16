from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from pathlib import Path

from playwright.async_api import Page

from config import PRODUCT_CREATE_URL, UPLOADS_DIR

logger = logging.getLogger(__name__)

# Section titles on the products/create page
SEC_DESC = "描述你销售的商品"
SEC_POINTS = "分享能突出商品主要卖点的关键词"
SEC_MEDIA = "想要出现在视频中的媒体素材"


async def goto_product_create(page: Page, force_fresh: bool = True):
    """Navigate to the products/create page.

    With force_fresh=True (default) we ALWAYS re-navigate so the form starts blank —
    otherwise the previous product's imported description / name / media images linger
    on the page (the SPA does not reset them on its own). A fresh navigation resets
    all fields and clears the media gallery.
    """
    if force_fresh or "products/create" not in (page.url or ""):
        logger.info("Fresh-navigating to product create page (was: %s)", page.url)
        await page.goto(PRODUCT_CREATE_URL, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(4)
    await page.wait_for_load_state("domcontentloaded")
    await asyncio.sleep(2)


async def close_stale_product_tabs(page: Page):
    """Close leftover tiktok.com/view/product tabs from previous runs.

    Each autofill opens a product-view tab to read reviews; without cleanup they
    accumulate across runs and a stale one can be mistakenly reused. Closes every
    view/product tab in the context (a fresh one is opened per run as needed).
    """
    closed = 0
    for p in list(page.context.pages):
        if p is page:
            continue
        if "view/product" in (p.url or ""):
            try:
                await p.close()
                closed += 1
            except Exception:
                pass
    if closed:
        logger.info("Closed %d stale view/product tab(s)", closed)


async def fill_product_url(page: Page, url: str) -> bool:
    """Fill the product URL and wait for TikTok to auto-import the product data.

    The page auto-imports once a valid URL is entered (no explicit button).
    Returns True if the import-success indicator appears.
    """
    url_input = page.locator('input[placeholder="输入链接"]')
    if await url_input.count() == 0:
        # Fallback: first ks-input on the page
        url_input = page.locator('ks-input-1-1-11 input').first
    await url_input.click()
    await asyncio.sleep(0.3)
    await page.keyboard.press("Control+A")
    await page.keyboard.press("Backspace")
    await asyncio.sleep(0.3)
    await url_input.fill(url)
    await asyncio.sleep(0.5)
    await url_input.press("Enter")
    logger.info("Filled product URL: %s", url)

    # Wait for import. Done when ANY of these is true:
    #   - success message appears
    #   - the description textarea has been populated
    #   - media images have loaded
    # (The success message often clears quickly, or never re-shows if the URL was
    # already imported — so we must also check for actual imported content.)
    for i in range(30):  # up to ~60s
        state = await page.evaluate(r"""() => {
            // success message
            for (const el of document.querySelectorAll('p, span, div')) {
                if (el.children.length > 0) continue;
                const t = (el.innerText || '').trim();
                if (t.includes('提取了所需内容')) return 'msg';
            }
            // description textarea populated
            const titles = [...document.querySelectorAll('[class*="field-title"]')];
            const dt = titles.find(e => (e.innerText || '').trim().startsWith('描述你销售的商品'));
            if (dt) {
                const tf = dt.parentElement.querySelector('ks-text-field-1-1-11');
                const inner = tf ? (tf.shadowRoot || tf).querySelector('textarea') : null;
                if (inner && (inner.value || '').trim().length > 5) return 'desc';
            }
            // media images loaded
            const media = [...document.querySelectorAll('img')].filter(
                im => (im.src || '').includes('creative-tool') && im.naturalWidth >= 200
            );
            if (media.length > 0) return 'media';
            return '';
        }""")
        if state:
            logger.info("Product import detected via '%s' after ~%ds", state, i * 2)
            await asyncio.sleep(2)
            return True
        await asyncio.sleep(2)

    logger.warning("Import-success message not detected; continuing anyway")
    return False


async def fill_product_name(page: Page, name: str) -> bool:
    """Fill the '商品或服务名称' input on the products/create page."""
    if not name:
        return False
    name_input = page.locator('input[placeholder="请输入商品名称"]')
    if await name_input.count() == 0:
        logger.info("Product name input not found, skipping")
        return False
    try:
        await name_input.first.click()
        await asyncio.sleep(0.2)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Delete")
        await asyncio.sleep(0.2)
        await name_input.first.fill(name)
        logger.info("Filled product name: %s", name[:60])
        return True
    except Exception as e:
        logger.warning("fill_product_name failed: %s", e)
        return False


async def _read_section_textarea(page: Page, section_title: str) -> str:
    """Read the current textarea value for a given section by its title."""
    return await page.evaluate(r"""(title) => {
        const titles = [...document.querySelectorAll('[class*="field-title"]')];
        const t = titles.find(e => (e.innerText || '').trim().startsWith(title));
        if (!t) return '';
        const container = t.parentElement;
        const tf = container.querySelector('ks-text-field-1-1-11, ks-input-1-1-11');
        if (!tf) return '';
        const inner = (tf.shadowRoot || tf).querySelector('textarea, input');
        return inner ? (inner.value || '') : '';
    }""", section_title)


async def _clear_section_textarea(page: Page, section_title: str):
    """Clear a section's textarea via keyboard so the component state updates too.

    Setting .value directly doesn't notify the framework; focusing the inner
    textarea and using select-all + delete does.
    """
    # Scope precisely: tag the inner textarea via JS, then act on it.
    tagged = await page.evaluate(r"""(title) => {
        const titles = [...document.querySelectorAll('[class*="field-title"]')];
        const t = titles.find(e => (e.innerText || '').trim().startsWith(title));
        if (!t) return false;
        const tf = t.parentElement.querySelector('ks-text-field-1-1-11, ks-input-1-1-11');
        if (!tf) return false;
        const ta = (tf.shadowRoot || tf).querySelector('textarea, input');
        if (!ta) return false;
        ta.setAttribute('data-autofill-clear', '1');
        return true;
    }""", section_title)
    if not tagged:
        return
    target = page.locator('[data-autofill-clear="1"]')
    try:
        await target.first.click()
        await asyncio.sleep(0.2)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Delete")
        await asyncio.sleep(0.2)
    except Exception as e:
        logger.warning("Clear textarea failed for '%s': %s", section_title, e)
    finally:
        try:
            await page.evaluate("""() => {
                const el = document.querySelector('[data-autofill-clear="1"]');
                if (el) el.removeAttribute('data-autofill-clear');
            }""")
        except Exception:
            pass


async def _click_ai_trigger_js(page: Page, section_title: str) -> bool:
    """JS-click the section's 'AI 建议' trigger button (requests suggestion generation).

    The trigger lives in an absolute overlay at the bottom of the textarea. We click
    the real ks-button (NOT the span inside the tooltip slot). JS .click() is used
    because the overlay can be obscured / zero-size to Playwright's actionability checks.
    """
    return await page.evaluate(r"""(title) => {
        const titles = [...document.querySelectorAll('[class*="field-title"]')];
        const t = titles.find(e => (e.innerText || '').trim().startsWith(title));
        if (!t) return false;
        const container = t.parentElement;
        for (const b of container.querySelectorAll('ks-button-1-1-11, button')) {
            const txt = (b.innerText || b.textContent || '').trim();
            if (txt !== 'AI 建议') continue;
            if (b.closest('[slot="content"]')) continue;
            const real = (b.shadowRoot && b.shadowRoot.querySelector('button')) || b;
            real.click();
            return true;
        }
        return false;
    }""", section_title)


async def _suggestion_ready(page: Page, section_title: str) -> bool:
    """True when the section's AI建议 tooltip holds a finished suggestion.

    The tooltip text reads '...生成了这条建议...' once ready; '生成中' while pending.
    """
    return await page.evaluate(r"""(title) => {
        const titles = [...document.querySelectorAll('[class*="field-title"]')];
        const t = titles.find(e => (e.innerText || '').trim().startsWith(title));
        if (!t) return false;
        const c = t.parentElement;
        for (const el of c.querySelectorAll('[slot="content"]')) {
            const x = (el.innerText || '').replace(/\s+/g, ' ').trim();
            if (x.includes('生成中')) return false;
            if (x.includes('生成了这条建议')) return true;
        }
        return false;
    }""", section_title)


async def _apply_suggestion_js(page: Page, section_title: str) -> bool:
    """JS-click the section's hidden '使用此建议' button to apply the suggestion.

    This button is permanently in the DOM at visibility:hidden, so Playwright's
    is_visible()/click() never fire on it — a direct JS .click() is required.
    """
    return await page.evaluate(r"""(title) => {
        const titles = [...document.querySelectorAll('[class*="field-title"]')];
        const t = titles.find(e => (e.innerText || '').trim().startsWith(title));
        if (!t) return false;
        const c = t.parentElement;
        for (const b of c.querySelectorAll('ks-button-1-1-11, button')) {
            if ((b.innerText || b.textContent || '').trim() !== '使用此建议') continue;
            const real = (b.shadowRoot && b.shadowRoot.querySelector('button')) || b;
            real.click();
            return true;
        }
        return false;
    }""", section_title)


async def grab_ai_suggestion(page: Page, section_title: str) -> str:
    """Request the AI建议 suggestion for a section, apply it, return the resulting text.

    Flow: JS-click the 'AI 建议' trigger → poll until the tooltip suggestion is ready
    → clear the textarea (the apply APPENDS) → JS-click the hidden '使用此建议' button
    → read the resulting value. Returns the pre-existing value (or "") if no suggestion
    becomes available for this product.
    """
    before = await _read_section_textarea(page, section_title)

    # 1. Request generation.
    triggered = await _click_ai_trigger_js(page, section_title)
    if not triggered:
        logger.info("Section '%s': no AI建议 trigger, skipping", section_title)
        return before

    # 2. Wait for a ready suggestion (generation is usually instant, allow ~24s).
    ready = False
    for _ in range(12):
        await asyncio.sleep(2)
        if await _suggestion_ready(page, section_title):
            ready = True
            break
    if not ready:
        logger.info("Section '%s': no suggestion produced, leaving as-is", section_title)
        return await _read_section_textarea(page, section_title)

    # 3. Clear existing text (apply appends), then 4. apply the suggestion.
    if before:
        await _clear_section_textarea(page, section_title)
        await asyncio.sleep(0.3)
    applied = await _apply_suggestion_js(page, section_title)
    logger.info("Section '%s': 使用此建议 applied=%s", section_title, applied)
    await asyncio.sleep(1.5)

    # 5. Read the resulting value (poll briefly for it to settle).
    if applied:
        for _ in range(5):
            val = await _read_section_textarea(page, section_title)
            if val and val != before:
                logger.info("Section '%s': AI suggestion applied (%d chars)", section_title, len(val))
                return val
            await asyncio.sleep(1)

    return await _read_section_textarea(page, section_title)


async def collect_media_images(page: Page) -> list[str]:
    """Return the list of media image URLs from the '媒体素材' section."""
    urls = await page.evaluate(r"""(title) => {
        const titles = [...document.querySelectorAll('[class*="field-title"]')];
        let t = titles.find(e => (e.innerText || '').trim().startsWith(title));
        // The media label may not be a field-title; fall back to any leaf text match
        if (!t) {
            t = [...document.querySelectorAll('*')].find(
                e => e.children.length === 0 && (e.innerText || '').includes(title)
            );
        }
        if (!t) return [];
        // Walk up to the section container
        let sec = t;
        for (let i = 0; i < 6; i++) {
            if (!sec.parentElement) break;
            sec = sec.parentElement;
            if (sec.className.toString().includes('info-form') ||
                sec.className.toString().includes('section-')) break;
        }
        const imgs = [...sec.querySelectorAll('img')];
        const seen = new Set();
        const out = [];
        for (const im of imgs) {
            const s = im.src || '';
            if (!s.startsWith('http')) continue;
            if (seen.has(s)) continue;
            seen.add(s);
            out.push(s);
        }
        return out;
    }""", SEC_MEDIA)
    logger.info("Collected %d media image URLs", len(urls))
    return urls


async def download_images(page: Page, urls: list[str]) -> list[str]:
    """Download each image URL via an in-page fetch (keeps auth/cookies), save to UPLOADS_DIR.

    Returns the list of saved local file paths.
    """
    UPLOADS_DIR.mkdir(exist_ok=True)
    saved: list[str] = []
    for i, url in enumerate(urls):
        try:
            # Use FileReader -> data URL inside the page: robust for binary (the
            # manual String.fromCharCode + btoa loop corrupts some WEBP payloads).
            data_url = await page.evaluate(r"""async (url) => {
                const resp = await fetch(url);
                if (!resp.ok) return null;
                const blob = await resp.blob();
                return await new Promise((resolve) => {
                    const fr = new FileReader();
                    fr.onload = () => resolve(fr.result);
                    fr.onerror = () => resolve(null);
                    fr.readAsDataURL(blob);
                });
            }""", url)
            if not data_url or "," not in data_url:
                logger.warning("download_images: empty response for %s", url)
                continue
            header, b64 = data_url.split(",", 1)
            ct = header.lower()
            ext = "jpg"
            if "png" in ct:
                ext = "png"
            elif "webp" in ct:
                ext = "webp"
            elif "jpeg" in ct or "jpg" in ct:
                ext = "jpg"
            fname = f"tt_media_{uuid.uuid4().hex[:8]}.{ext}"
            fpath = UPLOADS_DIR / fname
            fpath.write_bytes(base64.b64decode(b64))
            saved.append(str(fpath))
            logger.info("Downloaded media %d/%d -> %s", i + 1, len(urls), fname)
        except Exception as e:
            logger.warning("download_images: failed for %s: %s", url, e)
    return saved


async def autofill_from_url(page: Page, url: str, on_progress=None) -> dict:
    """Full autofill flow on the products/create page.

    Returns dict with: product_details, selling_points, image_paths (faces removed),
    removed_count, total_images.
    """
    from services.face_filter import filter_face_images

    async def progress(msg: str):
        if on_progress:
            await on_progress(msg)

    await progress("打开商品创建页...")
    # Close leftover product-view tabs from previous runs, then fresh-navigate so
    # the form starts completely blank (no lingering text/name/images).
    await close_stale_product_tabs(page)
    await goto_product_create(page, force_fresh=True)

    await progress("填入产品URL并导入...")
    await fill_product_url(page, url)

    await progress("获取商品描述(AI建议)...")
    product_details = await grab_ai_suggestion(page, SEC_DESC)

    await progress("获取商品卖点(AI建议)...")
    selling_points = await grab_ai_suggestion(page, SEC_POINTS)

    await progress("收集媒体图片...")
    img_urls = await collect_media_images(page)

    await progress(f"下载 {len(img_urls)} 张图片...")
    local_paths = await download_images(page, img_urls)

    await progress("人脸识别过滤...")
    kept, removed = filter_face_images(local_paths)

    # Clean up removed (face) images from disk
    for p in removed:
        try:
            Path(p).unlink()
        except Exception:
            pass

    # ── Product view page: product name + qualifying review photos ──
    product_name = ""
    review_paths: list[str] = []
    try:
        from browser.product_page import scrape_product_page
        scraped = await scrape_product_page(page, url, want_reviews=3, on_progress=on_progress)
        product_name = scraped.get("product_name", "")
        review_paths = scraped.get("review_image_paths", [])
        # Fill the scraped product name into the products/create name field.
        if product_name:
            # Switch back to the products/create page to fill the form.
            try:
                if "products/create" not in (page.url or ""):
                    await page.bring_to_front()
                await fill_product_name(page, product_name)
            except Exception as e:
                logger.warning("fill product name on create page failed: %s", e)
    except Exception as e:
        logger.warning("scrape_product_page failed: %s", e)

    # Review photos (hand-holding, no face) join the upload list.
    all_images = kept + review_paths

    await progress(f"完成：商品图 {len(kept)} 张 + 评论图 {len(review_paths)} 张，"
                   f"剔除 {len(removed)} 张含人脸")
    return {
        "product_name": product_name,
        "product_details": product_details,
        "selling_points": selling_points,
        "image_paths": all_images,
        "media_image_count": len(kept),
        "review_image_count": len(review_paths),
        "removed_count": len(removed),
        "total_images": len(local_paths),
    }
