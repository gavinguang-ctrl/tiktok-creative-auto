from __future__ import annotations

import asyncio
import logging

from playwright.async_api import Page

from browser.helpers import find_element

logger = logging.getLogger(__name__)

# The modal scroll container. TikTok now suffixes the id with the active tab
# (e.g. '...-container-top_ads'), so match by id PREFIX rather than an exact id.
MODAL_SCROLL = '[id^="chatbox-inspiration-modal-scroll-container"]'

# Tab div IDs inside the modal
TAB_IDS = {
    "top_ads": "#top_ads",
    "templates": "#templates",
    "tiktok_trends": "#trends",
}


async def _dismiss_existing_trend(page: Page):
    """Remove any already-selected trend/template card and close blocking modals."""
    # First close any open ks-modal (detail modal from previous interaction)
    for _ in range(3):
        modal = page.locator('ks-modal-1-1-11')
        if await modal.count() > 0:
            try:
                # Try close button inside the modal
                close_btn = page.locator('ks-modal-1-1-11 [class*="close"], ks-modal-1-1-11 ks-icon-close')
                if await close_btn.count() > 0 and await close_btn.first.is_visible():
                    await close_btn.first.click(force=True)
                    await asyncio.sleep(1)
                    logger.info("Closed blocking detail modal via close button")
                    continue
            except Exception:
                pass
            # Escape as fallback
            await page.keyboard.press("Escape")
            await asyncio.sleep(1)
            logger.info("Closed blocking modal via Escape")
        else:
            break

    # Then dismiss trend/template card (ks-icon-close in chat area)
    close_icons = page.locator('ks-icon-close')
    count = await close_icons.count()
    for i in range(count):
        try:
            if await close_icons.nth(i).is_visible(timeout=1000):
                await close_icons.nth(i).click(force=True)
                await asyncio.sleep(1)
                logger.info("Dismissed existing trend/template card")
                return
        except Exception:
            continue


async def click_tiktok_trend(page: Page):
    """Expand the TikTok trend dropdown to reveal the trend menu entry."""
    await _dismiss_existing_trend(page)

    # The trend area is a hover/click dropdown menu. Hover first (that's what
    # reveals the menu items), then click to pin it open.
    dd = page.locator('ks-dropdown-menu-1-1-11:has-text("TikTok")')
    if await dd.count() > 0:
        try:
            await dd.first.hover(force=True, timeout=3000)
            await asyncio.sleep(0.8)
        except Exception:
            pass
        await dd.first.click(force=True, no_wait_after=True)
        await asyncio.sleep(1.5)
        logger.info("Expanded TikTok trend dropdown")
        return

    # Fallback: try the button selector from config
    try:
        el = await find_element(page, "tiktok_trend_btn")
        await el.click(force=True)
        await asyncio.sleep(1)
        logger.info("Clicked TikTok trend button (fallback)")
    except Exception as e:
        logger.warning("click_tiktok_trend: neither dropdown nor button found: %s", e)


async def open_trend_selector(page: Page):
    """Open the trend modal by clicking the trend menu entry.

    The dropdown entry's label changed from 'Select a trend' to 'Trending on
    TikTok' (2026-06); we try the current label first and fall back to the old one.
    """
    # Match the current entry, falling back to the old label.
    select_trend = page.locator('text="Trending on TikTok"').or_(
        page.locator('text="Select a trend"'))

    # It might already be visible (dropdown expanded), or need expanding
    for attempt in range(3):
        if await select_trend.count() > 0:
            try:
                vis = await select_trend.first.is_visible(timeout=2000)
            except Exception:
                vis = False
            if vis:
                try:
                    await select_trend.first.click(force=True, no_wait_after=True, timeout=5000)
                    await asyncio.sleep(3)
                    logger.info("Clicked trend menu entry")
                    break
                except Exception as e:
                    logger.warning("Click trend menu entry failed: %s, retrying", e)
                    await asyncio.sleep(1)
                    continue

        # If not visible, try expanding dropdown again (hover then click)
        dd = page.locator('ks-dropdown-menu-1-1-11:has-text("TikTok")')
        if await dd.count() > 0:
            try:
                await dd.first.hover(force=True, timeout=3000)
                await asyncio.sleep(0.8)
                await dd.first.click(force=True, no_wait_after=True, timeout=5000)
            except Exception:
                pass
            await asyncio.sleep(1.5)
        await asyncio.sleep(1)

    # Wait for modal scroll container to appear
    modal = page.locator(MODAL_SCROLL)
    for _ in range(8):
        if await modal.count() > 0 and await modal.first.is_visible():
            logger.info("Trend modal opened")
            return
        await asyncio.sleep(1)

    logger.warning("Trend modal did not appear after clicking trend menu entry")


async def select_tab(page: Page, tab_name: str):
    """Click the specified tab in the trend modal.

    tab_name: "top_ads" | "templates" | "tiktok_trends"
    Uses tab div IDs: #top_ads, #templates, #trends
    """
    tab_id = TAB_IDS.get(tab_name)
    if tab_id:
        tab_el = page.locator(tab_id)
        if await tab_el.count() > 0:
            await tab_el.first.click()
            await asyncio.sleep(1.5)
            logger.info("Selected tab by ID: %s -> %s", tab_name, tab_id)
            return

    # Fallback: text match
    from config import TAB_LABELS
    label = TAB_LABELS.get(tab_name, tab_name)
    tab_text = page.locator(f':text-is("{label}")')
    if await tab_text.count() > 0:
        await tab_text.first.click()
        await asyncio.sleep(1.5)
        logger.info("Selected tab by text: %s", label)
        return

    logger.warning("Tab '%s' not found (tried ID %s and text '%s')", tab_name, tab_id, label)


async def select_category_tab(page: Page, category: str):
    """In the trend modal, select category from the industry dropdown."""
    if not category:
        return

    try:
        # Find ks-select inside or near the modal
        industry_select = page.locator(f'{MODAL_SCROLL} ks-select-1-1-11, ks-select-1-1-11:near({MODAL_SCROLL})')
        if await industry_select.count() == 0:
            # Broader search
            industry_select = page.locator('ks-select-1-1-11')
        if await industry_select.count() == 0:
            logger.warning("Industry dropdown not found, skipping")
            return

        await industry_select.first.click()
        await asyncio.sleep(1)

        option = page.locator(f':text-is("{category}")')
        if await option.count() > 0:
            try:
                await option.first.click(force=True, timeout=5000)
            except Exception:
                await option.first.dispatch_event("click")
            logger.info("Selected industry: %s", category)
            await asyncio.sleep(1)
        else:
            option2 = page.locator(f':text("{category}")')
            if await option2.count() > 0:
                try:
                    await option2.first.click(force=True, timeout=5000)
                except Exception:
                    await option2.first.dispatch_event("click")
                logger.info("Selected industry (partial): %s", category)
                await asyncio.sleep(1)
            else:
                logger.warning("Industry '%s' not found, closing dropdown", category)
                await industry_select.first.click()
                await asyncio.sleep(0.5)
    except Exception as e:
        logger.warning("select_category_tab failed: %s, skipping", e)
        await asyncio.sleep(0.5)


async def select_region(page: Page, region_candidates: list[str] | str):
    """In the trend modal, select region/country from the second dropdown."""
    if not region_candidates:
        return
    if isinstance(region_candidates, str):
        region_candidates = [region_candidates]

    try:
        selects = page.locator('ks-select-1-1-11')
        count = await selects.count()
        if count < 2:
            logger.warning("Region dropdown not found (only %d selects), skipping", count)
            return

        region_select = selects.nth(1)
        await region_select.click()
        await asyncio.sleep(1.5)

        selected = False
        for candidate in region_candidates:
            if selected:
                break
            option = page.locator(f':text-is("{candidate}")')
            if await option.count() > 0:
                try:
                    await option.first.click(force=True, timeout=5000)
                    selected = True
                    logger.info("Selected region: %s", candidate)
                except Exception:
                    try:
                        await option.first.dispatch_event("click")
                        selected = True
                    except Exception:
                        pass
            if selected:
                break
            option2 = page.locator(f':text("{candidate}")')
            if await option2.count() > 0:
                try:
                    await option2.first.click(force=True, timeout=5000)
                    selected = True
                    logger.info("Selected region (partial): %s", candidate)
                except Exception:
                    try:
                        await option2.first.dispatch_event("click")
                        selected = True
                    except Exception:
                        pass

        if selected:
            await asyncio.sleep(1)
        else:
            logger.warning("Region candidates %s not found, closing dropdown", region_candidates)
            try:
                await region_select.click()
            except Exception:
                pass
            await asyncio.sleep(0.5)
    except Exception as e:
        logger.warning("select_region failed: %s, skipping", e)
        await asyncio.sleep(0.5)


async def get_card_count(page: Page, tab_name: str = "") -> int:
    """Return the number of selectable trend cards in the current tab.

    All tabs now use 'Create your own' buttons (one per card).
    Retries a few times to allow content to load after filter changes.
    """
    for attempt in range(6):
        btns = page.locator(f'{MODAL_SCROLL} ks-button-1-1-11:has-text("Create your own")')
        count = await btns.count()
        if count > 0:
            logger.info("Card count (%s): %d (attempt %d)", tab_name or "current", count, attempt + 1)
            return count
        # Wait for content to load (industry/region filter may trigger reload)
        await asyncio.sleep(2)

    # Final fallback: cursor-pointer
    cards = page.locator(f'{MODAL_SCROLL} [class*="cursor-pointer"]')
    count = await cards.count()
    if count > 0:
        logger.info("Card count (%s): %d (cursor-pointer fallback)", tab_name or "current", count)
        return count

    logger.warning("Card count (%s): 0 after all retries", tab_name or "current")
    return 0


async def select_trend_item(page: Page, trend_index: int, tab_name: str = ""):
    """Select the nth trend card by hovering it and clicking 'Create your own'.

    Each card has a hover-reveal 'Create your own' button. Hovering makes it
    interactable, then clicking it directly applies the trend to the chat.
    """
    create_btns = page.locator(f'{MODAL_SCROLL} ks-button-1-1-11:has-text("Create your own")')
    count = await create_btns.count()
    if count == 0:
        raise RuntimeError(f"No trend cards found in modal ({tab_name})")

    actual_index = trend_index % count
    target_btn = create_btns.nth(actual_index)

    # Hover the card to reveal the button, then force-click it
    try:
        await target_btn.hover(force=True, timeout=3000)
        await asyncio.sleep(0.5)
    except Exception:
        pass  # hover may fail but force-click still works

    await target_btn.click(force=True, no_wait_after=True)
    logger.info("Clicked 'Create your own' on card %d/%d (%s)", actual_index + 1, count, tab_name or "current")
    await asyncio.sleep(3)

    # Close any remaining panels (Escape twice to ensure clean state)
    await page.keyboard.press("Escape")
    await asyncio.sleep(1)
    await page.keyboard.press("Escape")
    await asyncio.sleep(1)
    logger.info("Closed panels after trend selection")


async def confirm_trend(page: Page):
    """Click the confirm button at bottom of the trend modal.

    Tries both English ('Select') and Chinese text.
    """
    # Look for Select/确认 button (NOT "Select a trend")
    confirm_btn = page.locator(
        'ks-button-1-1-11:has-text("Select"):not(:has-text("Select a")), '
        'button:has-text("Select"):not(:has-text("Select a"))'
    )
    if await confirm_btn.count() > 0:
        await confirm_btn.last.click()
        logger.info("Clicked confirm button (Select)")
        await asyncio.sleep(1)
        return

    # Chinese variant
    confirm_cn = page.locator('ks-button-1-1-11:has-text("选择"), button:has-text("选择")')
    if await confirm_cn.count() > 0:
        await confirm_cn.last.click()
        logger.info("Clicked confirm button (选择)")
        await asyncio.sleep(1)
        return

    # Primary type button
    primary_btn = page.locator('ks-button-1-1-11[type="primary"], button[type="primary"]')
    if await primary_btn.count() > 0:
        await primary_btn.last.click()
        logger.info("Clicked confirm button (primary)")
        await asyncio.sleep(1)
        return

    logger.warning("No confirm button found in trend modal")


async def click_create_my_own(page: Page):
    """For TikTok trends: click 'Create your own' on the Trend insights page.

    The button has pointer-events-none and opacity-0 by default (hover-reveal),
    so we must use force click or JS dispatch.
    """
    await asyncio.sleep(3)

    btn = page.locator('button:has-text("Create your own"), ks-button-1-1-11:has-text("Create your own")')
    for _ in range(6):
        if await btn.count() > 0:
            try:
                # Force click bypasses pointer-events-none overlay
                await btn.first.click(force=True, timeout=5000)
                logger.info("Clicked 'Create your own' (force)")
                await asyncio.sleep(2)
                return
            except Exception:
                pass
            # JS dispatch as backup
            try:
                await btn.first.dispatch_event("click")
                logger.info("Clicked 'Create your own' (dispatch)")
                await asyncio.sleep(2)
                return
            except Exception:
                pass
        await asyncio.sleep(1.5)

    # JS fallback: find and click directly
    clicked = await page.evaluate("""() => {
        const btns = document.querySelectorAll('button, ks-button-1-1-11, [role="button"]');
        for (const btn of btns) {
            const text = (btn.textContent || '').trim().toLowerCase();
            if (text.includes('create your own') || text.includes('create my own')) {
                btn.click();
                return true;
            }
        }
        return false;
    }""")
    if clicked:
        logger.info("Clicked 'Create your own' via JS")
        await asyncio.sleep(2)
    else:
        logger.warning("'Create your own' button not found")
