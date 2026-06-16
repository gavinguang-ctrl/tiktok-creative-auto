from __future__ import annotations

import asyncio
import glob
import logging
import os
import shutil
import time
from datetime import timedelta
from pathlib import Path

from playwright.async_api import Page

from browser.helpers import cdp_click
from browser.chat import (
    advance_single_conversation, click_sidebar_by_title,
    has_fatal_error, count_generating_status,
)
from config import (
    DOWNLOADS_DIR, HISTORY_URL, TIKTOK_CREATIVE_URL,
    HISTORY_POLL_INTERVAL_S, HISTORY_MAX_WAIT_S,
)

logger = logging.getLogger(__name__)


def _to_utc_stamp(local_dt, offset_s: int = 0) -> str:
    """Convert a local datetime to a UTC 'YYYYMMDDHHMMSS' string (card cid format).

    offset_s shifts the moment before conversion (e.g. -60 for a start margin,
    +300 for an end margin).
    """
    t = (local_dt.astimezone() + timedelta(seconds=offset_s)).utctimetuple()
    return "{:04d}{:02d}{:02d}{:02d}{:02d}{:02d}".format(
        t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec,
    )


async def download_and_advance_loop(
    page: Page,
    task_id: str,
    task_started_at,
    submitted_titles: list[str],
    dead_titles: list[str],
    pending_advance_titles: list[str],
    on_progress=None,
    submit_end_at=None,
    target_cids: set[str] | None = None,
):
    """Check half-done tasks in chat, then download completed videos from history.

    Each poll round:
      1. Go to chat page, check each submitted conversation for half-done tasks
      2. Go to history page, download completed videos
      3. Wait and repeat

    Videos are claimed only within the task's time window [start, submit_end].
    Because the queue runs tasks strictly serially, bounding by submit_end keeps
    each task from sweeping in videos created by later tasks.
    """
    DOWNLOADS_DIR.mkdir(exist_ok=True)
    results: list[str] = []
    downloaded_ids: dict[str, str] = {}
    permanently_failed_ids: set[str] = set()
    chat_checked: set[str] = set()

    to_download = set(submitted_titles) - set(dead_titles)
    if not to_download:
        return results

    # When target_cids is provided, use its count as the download goal
    # (it's already deduplicated and in the same format as downloaded_ids keys)
    download_goal = len(target_cids) if target_cids else len(to_download)

    window_start_str = _to_utc_stamp(task_started_at, offset_s=-60)
    # Upper bound: a margin after the last submission, so all of this task's
    # videos (created during submission) are included but later tasks' are not.
    window_end_str = _to_utc_stamp(submit_end_at, offset_s=300) if submit_end_at else ""
    logger.info("download_and_advance_loop: window=[%s..%s], to_download=%d, target_cids=%d",
                window_start_str, window_end_str or "∞", len(to_download),
                len(target_cids) if target_cids else 0)

    elapsed = 0
    first_round = True

    while elapsed < HISTORY_MAX_WAIT_S:
        done_count = len(downloaded_ids) + len(permanently_failed_ids)
        if done_count >= download_goal:
            break

        if on_progress:
            await on_progress(f"轮询: 已下载 {len(downloaded_ids)}/{download_goal}, 失败 {len(permanently_failed_ids)}")

        # Step 1: Check half-done tasks in chat
        titles_to_check = [t for t in submitted_titles if t not in chat_checked and t not in permanently_failed_ids]
        if titles_to_check and (first_round or pending_advance_titles):
            if on_progress:
                await on_progress(f"检查 {len(titles_to_check)} 个任务的聊天状态...")
            try:
                await page.goto(TIKTOK_CREATIVE_URL, wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            await asyncio.sleep(5)

            for title in titles_to_check:
                ok = await click_sidebar_by_title(page, title)
                if not ok:
                    chat_checked.add(title)
                    continue

                # Auto-click reply button if present (advance the conversation)
                from browser.chat import try_click_first_reply
                if await try_click_first_reply(page):
                    await asyncio.sleep(5)

                fatal = await has_fatal_error(page)
                if fatal:
                    permanently_failed_ids.add(title)
                    logger.info("Chat task '%s' has fatal error: %s", title[:20], fatal)
                    chat_checked.add(title)
                    continue

                gen_count = await count_generating_status(page)
                if gen_count > 0:
                    logger.info("Chat task '%s' is generating, OK", title[:20])
                    chat_checked.add(title)
                    continue

                logger.info("Chat task '%s' is half-done, advancing...", title[:20])
                if on_progress:
                    await on_progress(f"推进半吊子任务: {title[:20]}...")
                outcome = await advance_single_conversation(page, budget_s=300)
                if outcome == "dead":
                    permanently_failed_ids.add(title)
                chat_checked.add(title)

            first_round = False

        # Step 2: Download from history page
        if on_progress:
            await on_progress("检查 history 页面下载...")
        try:
            await page.goto(HISTORY_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            logger.warning("Navigate to history failed: %s", e)
        await asyncio.sleep(8)

        cards = await _extract_all_cards(page)
        logger.info("History: %d cards found", len(cards))

        for card in cards:
            status = card.get("status", "unknown")
            if status != "downloadable":
                if status == "failed":
                    cid = card.get("name", f"card_{card['index']}")
                    permanently_failed_ids.add(cid)
                continue

            # Open popup to get real cid and download
            if not await _click_card_open_popup(page, card["index"]):
                continue

            info = await _get_popup_info(page)
            cid = info.get("name", "") or card.get("name", "") or f"card_{card['index']}"

            if cid in downloaded_ids or cid in permanently_failed_ids:
                await _close_popup(page)
                continue

            # If target_cids provided, only claim videos belonging to this batch
            if target_cids and cid not in target_cids:
                await _close_popup(page)
                continue

            if info.get("status") == "failed":
                permanently_failed_ids.add(cid)
                await _close_popup(page)
                continue

            save_path = str(DOWNLOADS_DIR / f"{cid}.mp4")
            if os.path.exists(save_path):
                downloaded_ids[cid] = save_path
                await _close_popup(page)
                continue

            ok = await _download_from_popup(page, save_path)
            if ok:
                results.append(save_path)
                downloaded_ids[cid] = save_path
                if on_progress:
                    await on_progress(f"已下载 {len(downloaded_ids)}/{download_goal}")
            await _close_popup(page)

        if len(downloaded_ids) + len(permanently_failed_ids) >= download_goal:
            break

        if on_progress:
            await on_progress(f"已下载 {len(downloaded_ids)}/{download_goal}，{HISTORY_POLL_INTERVAL_S}s后再检查...")
        await asyncio.sleep(HISTORY_POLL_INTERVAL_S)
        elapsed += HISTORY_POLL_INTERVAL_S

    logger.info("download_and_advance_loop done: %d downloaded, %d failed", len(downloaded_ids), len(permanently_failed_ids))
    return results


async def rescan_downloads(page: Page, task_started_at, existing_cids: set[str], on_progress=None, submit_end_at=None) -> list[str]:
    """Single-pass probe of the history page for NEW downloadable videos.

    Used by the download center's 'rescan' feature: no conversation advancing,
    just open the history page once and download anything that isn't already in
    existing_cids. Returns the new file paths.

    existing_cids is mutated in-place (shared across tasks in a batch rescan),
    so that a video claimed by one task won't be re-claimed by the next.

    Navigation is skipped if the page is already on the history URL (avoids
    redundant page reloads when called in a loop for multiple tasks).
    """
    DOWNLOADS_DIR.mkdir(exist_ok=True)
    new_files: list[str] = []

    # Only navigate if not already on the history page
    current_url = page.url or ""
    if HISTORY_URL not in current_url:
        try:
            await page.goto(HISTORY_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            logger.warning("Rescan: navigate to history failed: %s", e)
        await asyncio.sleep(8)

    cards = await _extract_all_cards(page)
    logger.info("Rescan: %d cards found", len(cards))

    for card in cards:
        if card.get("status") != "downloadable":
            continue

        # Open popup to get real cid
        if not await _click_card_open_popup(page, card["index"]):
            continue

        info = await _get_popup_info(page)
        cid = info.get("name", "") or card.get("name", "") or f"card_{card['index']}"

        if cid in existing_cids:
            await _close_popup(page)
            continue

        save_path = str(DOWNLOADS_DIR / f"{cid}.mp4")
        if os.path.exists(save_path):
            if cid not in existing_cids:
                new_files.append(save_path)
                existing_cids.add(cid)
            await _close_popup(page)
            continue

        ok = await _download_from_popup(page, save_path)
        if ok:
            new_files.append(save_path)
            existing_cids.add(cid)
            if on_progress:
                await on_progress(f"新增下载 {len(new_files)}")
        await _close_popup(page)

    logger.info("Rescan done: %d new files", len(new_files))
    return new_files


async def _extract_all_cards(page: Page, window_start_str: str = "", window_end_str: str = "") -> list[dict]:
    """Get all visible history cards from the grid container.

    New TikTok layout uses a CSS grid; each child is a card.
    Cards with a <video> element are downloadable; others are generating/failed.
    Since card text no longer shows 'Creative agent_TIMESTAMP', we derive a cid
    from the video src URL hash or use positional index as fallback.
    """
    cards = []
    for _ in range(15):
        cards = await page.evaluate("""() => {
            const grid = document.querySelector('[class*="grid-cols"]');
            if (!grid) return [];
            const children = [...grid.children];
            const results = [];
            for (let i = 0; i < children.length; i++) {
                const child = children[i];
                const r = child.getBoundingClientRect();
                if (r.width < 50 || r.height < 50 || r.x < 0) continue;

                const txt = (child.innerText || '').trim();
                const video = child.querySelector('video');
                const videoSrc = video ? (video.src || video.getAttribute('src') || '') : '';

                // Derive a cid from video URL (use vid= param or URL hash)
                let cid = '';
                if (videoSrc) {
                    const vidMatch = videoSrc.match(/vid=([^&]+)/);
                    if (vidMatch) {
                        cid = vidMatch[1];
                    } else {
                        // Use hash portion of the path as unique id
                        const pathParts = new URL(videoSrc).pathname.split('/');
                        const hashPart = pathParts.find(p => /^[a-f0-9]{20,}$/.test(p));
                        if (hashPart) cid = hashPart;
                    }
                }

                let status = 'unknown';
                if (video && videoSrc) {
                    status = 'downloadable';
                } else if (txt.includes('正在生成') || txt.includes('Generating')) {
                    status = 'generating';
                } else if (txt.includes('失败') || txt.includes('Failed') || txt.includes('fail')) {
                    status = 'failed';
                }

                results.push({
                    index: i,
                    name: cid,
                    status: status,
                    videoSrc: videoSrc,
                    inWindow: true
                });
            }
            return results;
        }""")
        if len(cards) > 0:
            break
        await asyncio.sleep(2)
    logger.info("History page: %d cards found", len(cards))
    return cards



async def _click_card_open_popup(page: Page, card_index: int) -> bool:
    """Click the nth card in the grid to open its detail popup."""
    # Close any existing popup
    modal = page.locator('.byted-content-container.byted-modal-content-container')
    if await modal.count() > 0 and await modal.first.is_visible():
        await page.keyboard.press("Escape")
        await asyncio.sleep(2)

    box = await page.evaluate("""(idx) => {
        const grid = document.querySelector('[class*="grid-cols"]');
        if (!grid) return null;
        const children = [...grid.children];
        if (idx >= children.length) return null;
        const child = children[idx];
        child.scrollIntoView({block: 'center'});
        const rect = child.getBoundingClientRect();
        return {x: rect.x + rect.width/2, y: rect.y + rect.height/4};
    }""", card_index)

    if not box:
        return False

    await cdp_click(page, box["x"], box["y"])
    await asyncio.sleep(4)

    # Check if popup appeared (new selector)
    modal = page.locator('.byted-content-container.byted-modal-content-container')
    return await modal.count() > 0 and await modal.first.is_visible()


async def _get_popup_info(page: Page) -> dict:
    """Read cid and status from the open popup."""
    return await page.evaluate("""() => {
        const modal = document.querySelector('.byted-content-container.byted-modal-content-container');
        if (!modal) return { status: 'unknown', name: '' };

        const txt = (modal.innerText || '');
        let name = '';
        const nameMatch = txt.match(/Creative agent_(\\d{14})/);
        if (nameMatch) name = 'Creative agent_' + nameMatch[1];

        let status = 'unknown';
        if (txt.includes('失败') || txt.includes('Failed')) {
            status = 'failed';
        } else if (txt.includes('正在生成') || txt.includes('Generating')) {
            status = 'generating';
        } else if (txt.includes('已完成') || txt.includes('已导出') || txt.includes('Completed')) {
            status = 'downloadable';
        }

        // Also check if download button exists and is enabled
        const btns = modal.querySelectorAll('ks-button-1-1-11');
        for (const btn of btns) {
            if ((btn.innerText || '').trim() === '下载' || (btn.innerText || '').trim() === 'Download') {
                status = 'downloadable';
                break;
            }
        }

        return { status, name };
    }""")


async def _download_from_popup(page: Page, save_path: str) -> bool:
    """Click the download button in popup via JS click and wait for file."""
    # Set CDP download behavior (may not stick on externally-launched Chrome)
    try:
        cdp_session = await page.context.new_cdp_session(page)
        await cdp_session.send("Page.setDownloadBehavior", {
            "behavior": "allow",
            "downloadPath": str(DOWNLOADS_DIR.resolve()),
        })
    except Exception as e:
        logger.warning("CDP setDownloadBehavior failed: %s", e)

    # Also try Browser.setDownloadBehavior (more reliable for attached browsers)
    try:
        await cdp_session.send("Browser.setDownloadBehavior", {
            "behavior": "allow",
            "downloadPath": str(DOWNLOADS_DIR.resolve()),
        })
    except Exception:
        pass

    # JS click the download button (more reliable than CDP mouse events)
    clicked = await page.evaluate("""() => {
        const modal = document.querySelector('.byted-content-container.byted-modal-content-container');
        if (!modal) return false;
        const btns = modal.querySelectorAll('ks-button-1-1-11');
        for (const btn of btns) {
            const t = (btn.innerText || '').trim();
            if (t === '下载' || t === 'Download') {
                btn.click();
                return true;
            }
        }
        return false;
    }""")

    if not clicked:
        logger.warning("Download button not found in popup")
        return False

    logger.info("JS-clicked download button, waiting for file...")
    now = time.time()

    # Monitor both project downloads dir AND Chrome's default downloads dir
    chrome_downloads = Path(os.path.expanduser("~/Downloads"))
    search_dirs = [DOWNLOADS_DIR, chrome_downloads]

    for _ in range(60):
        await asyncio.sleep(2)
        new_files = []
        for d in search_dirs:
            new_files.extend(
                f for f in glob.glob(str(d / "*.mp4"))
                if os.path.getmtime(f) >= now - 2
            )
        if new_files:
            src = max(new_files, key=os.path.getmtime)
            await asyncio.sleep(3)
            # Check file is not still being written (.crdownload gone, size stable)
            if not os.path.exists(src):
                continue
            final_size = os.path.getsize(src)
            await asyncio.sleep(1)
            if os.path.getsize(src) == final_size and final_size > 1000:
                # Move to target save_path regardless of where it landed
                if os.path.abspath(src) != os.path.abspath(save_path):
                    shutil.move(src, save_path)
                logger.info("Downloaded %s (%d bytes, from %s)", save_path, final_size, Path(src).parent.name)
                return True
    logger.warning("Download timed out for %s", save_path)
    return False


async def _close_popup(page: Page):
    """Close the modal popup."""
    try:
        await page.keyboard.press("Escape")
        await asyncio.sleep(1)
    except Exception:
        pass


async def _select_status_filter(page: Page, status: str) -> bool:
    """Select a status filter from the third KS-SELECT dropdown on history page."""
    box = await page.evaluate("""() => {
        const selects = document.querySelectorAll('ks-select-1-1-11');
        if (selects.length >= 3) {
            const el = selects[2];
            const rect = el.getBoundingClientRect();
            return {x: rect.x + rect.width/2, y: rect.y + rect.height/2};
        }
        return null;
    }""")

    if not box:
        logger.warning("Could not find status filter dropdown")
        return False

    await cdp_click(page, box['x'], box['y'])
    await asyncio.sleep(2)

    opt_loc = page.locator(f'text="{status}"')
    for _ in range(3):
        if await opt_loc.count() > 0:
            el = await opt_loc.first.element_handle()
            if el:
                opt_box = await el.evaluate("""el => {
                    let target = el;
                    for (let i = 0; i < 5 && target; i++) {
                        const r = target.getBoundingClientRect();
                        if (r.width > 20 && r.height > 10 && r.y > 0) {
                            return {x: r.x + r.width/2, y: r.y + r.height/2};
                        }
                        target = target.parentElement || target.parentNode;
                    }
                    return null;
                }""")
                if opt_box and opt_box['y'] > 0:
                    await cdp_click(page, opt_box['x'], opt_box['y'])
                    await asyncio.sleep(3)
                    logger.info("Selected status filter: %s", status)
                    return True
        await asyncio.sleep(1)

    logger.warning("Could not click option '%s'", status)
    await page.keyboard.press("Escape")
    await asyncio.sleep(1)
    return False
