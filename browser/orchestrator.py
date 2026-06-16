from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from playwright.async_api import Page

from browser.helpers import find_element, retry, dismiss_modal, OnProgress
from browser.images import paste_images, clear_all_images
from browser.trends import (
    click_tiktok_trend, open_trend_selector, select_tab,
    select_category_tab, select_region, select_trend_item,
    get_card_count,
)
from browser.chat import click_new_chat, fill_prompt, click_send
from models.schemas import InputData
from services.template import render_prompt
from config import TIKTOK_CREATIVE_URL, COUNTRY_TO_REGION

logger = logging.getLogger(__name__)


async def run_scripted_steps(
    page: Page,
    input_data: InputData,
    trend_index: int,
    on_progress: OnProgress | None = None,
    trend_source_override: str | None = None,
):
    """Execute one full round on TikTok Creative Studio.

    Flow: new chat -> fill prompt -> paste images -> select trend -> send
    Returns conversation title for tracking.

    trend_source_override: if provided, use this instead of input_data.trend_source
    (used when cycling through tabs).
    """
    trend_source = trend_source_override or input_data.trend_source

    async def progress(msg: str):
        if on_progress:
            await on_progress(msg)

    # Ensure we're on the chat page
    if "/chat" not in page.url:
        await progress("返回聊天页面...")
        try:
            await page.goto(TIKTOK_CREATIVE_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            logger.warning("Navigate to chat page failed: %s", e)
        await asyncio.sleep(3)

    await progress("等待页面加载...")
    await page.wait_for_load_state("domcontentloaded")
    await asyncio.sleep(2)

    # Step 1: Start fresh conversation
    await progress("开启新对话...")
    await retry(lambda: click_new_chat(page), "New chat")
    await clear_all_images(page)

    # Step 2: Fill prompt
    await progress("填入提示词...")
    prompt = input_data.custom_prompt if input_data.custom_prompt.strip() else render_prompt(input_data)
    await retry(lambda: fill_prompt(page, prompt), "Fill prompt")

    # Step 3: Paste images
    if input_data.image_paths:
        await progress("上传图片到输入框...")
        await paste_images(page, input_data.image_paths)
        await progress("图片处理完成")

    # Step 4: Open trend selector and select tab
    try:
        await progress(f"打开趋势选择 ({trend_source})...")
        await retry(lambda: click_tiktok_trend(page), "Click TikTok trend")
        await retry(lambda: open_trend_selector(page), "Open trend selector")
        await select_tab(page, trend_source)
    except Exception as e:
        logger.warning("Failed to open trend selector: %s", e)
        await progress(f"打开趋势选择失败: {e}，跳过此轮...")
        return ""

    # Step 5: Select category (industry)
    if input_data.category:
        await progress(f"选择行业: {input_data.category}")
        await select_category_tab(page, input_data.category)

    # Step 5b: Select region (only for top_ads)
    if trend_source == "top_ads":
        region_candidates = COUNTRY_TO_REGION.get(input_data.country, [])
        if region_candidates:
            await progress(f"选择地区: {region_candidates[0]}")
            await select_region(page, region_candidates)

    # Step 6: Select trend item
    try:
        await progress(f"选择第 {trend_index + 1} 个趋势...")
        await retry(lambda: select_trend_item(page, trend_index, tab_name=trend_source), "Select trend item")
    except Exception as e:
        logger.warning("Failed to select trend item: %s", e)
        await progress(f"选择趋势失败: {e}，跳过此轮...")
        await page.keyboard.press("Escape")
        await asyncio.sleep(1)
        return ""

    # Step 7: All tabs now use "Create your own" button click in select_trend_item.
    # No separate confirm step needed — the trend is applied directly.
    await asyncio.sleep(1)

    # Step 8: Send
    try:
        await progress("发送生成请求...")
        await retry(lambda: click_send(page), "Click send")
    except Exception as e:
        logger.warning("Failed to send: %s", e)
        await progress(f"发送失败: {e}，跳过此轮...")
        return ""

    await progress("提交完成")
    await asyncio.sleep(3)

    # Read conversation title from sidebar
    title = ""
    try:
        sidebar_items = page.locator('div.cursor-pointer.items-center.gap-4')
        if await sidebar_items.count() > 0:
            title = (await sidebar_items.first.text_content() or "").strip()[:60]
    except Exception as e:
        logger.warning("Sidebar title lookup failed: %s", e)

    if not title:
        title = f"__sent_{datetime.now().strftime('%Y%m%d%H%M%S')}_{trend_index}"
        logger.warning("Sidebar title empty, using placeholder: %s", title)
    logger.info("Current conversation title: %s", title)
    return title
