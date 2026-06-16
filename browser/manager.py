from __future__ import annotations

import asyncio
import json
import subprocess
import logging
from pathlib import Path
from playwright.async_api import async_playwright, Browser, BrowserContext, Page

from config import CHROME_PATH, CDP_PORT, CDP_URL, TIKTOK_CREATIVE_URL, BASE_DIR, DOWNLOADS_DIR

logger = logging.getLogger(__name__)


class BrowserManager:
    def __init__(self):
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._chrome_process = None

    async def launch_chrome(self):
        user_data_dir = BASE_DIR / "chrome_profile"
        # Patch Chrome Preferences BEFORE launch so download dir is correct
        self._patch_chrome_download_prefs(user_data_dir)
        self._chrome_process = subprocess.Popen(
            [
                CHROME_PATH,
                f"--remote-debugging-port={CDP_PORT}",
                f"--user-data-dir={user_data_dir}",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.sleep(3)
        logger.info("Chrome launched with CDP on port %d, profile=%s", CDP_PORT, user_data_dir)

    @staticmethod
    def _patch_chrome_download_prefs(user_data_dir: Path):
        """Overwrite Chrome Preferences to force download directory BEFORE launch."""
        prefs_file = user_data_dir / "Default" / "Preferences"
        if not prefs_file.exists():
            return
        try:
            data = json.loads(prefs_file.read_text(encoding="utf-8"))
            dl_path = str(DOWNLOADS_DIR.resolve())
            changed = False
            if data.get("download", {}).get("default_directory") != dl_path:
                data.setdefault("download", {})["default_directory"] = dl_path
                data["download"]["prompt_for_download"] = False
                changed = True
            if data.get("savefile", {}).get("default_directory") != dl_path:
                data.setdefault("savefile", {})["default_directory"] = dl_path
                changed = True
            if changed:
                prefs_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                logger.info("Patched Chrome Preferences: download dir -> %s", dl_path)
        except Exception as e:
            logger.warning("Failed to patch Chrome Preferences: %s", e)

    async def connect(self) -> BrowserContext:
        # Reuse the cached context only if the browser is still connected.
        # Chrome may have been closed/restarted since we last connected, which
        # leaves a stale context that raises TargetClosedError on use.
        if self._context and self._browser and self._browser.is_connected():
            try:
                _ = self._context.pages  # touch to confirm it is still alive
                return self._context
            except Exception:
                logger.info("Cached context is stale, reconnecting...")
        await self._reset_connection()

        if self._playwright is None:
            self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.connect_over_cdp(CDP_URL)
        except Exception:
            logger.info("Chrome not running, launching...")
            await self.launch_chrome()
            self._browser = await self._playwright.chromium.connect_over_cdp(CDP_URL)

        # A freshly launched Chrome may not have a context yet; wait for one.
        for _ in range(10):
            if self._browser.contexts:
                break
            await asyncio.sleep(0.5)
        if not self._browser.contexts:
            raise RuntimeError("Connected to Chrome but no browser context is available")
        self._context = self._browser.contexts[0]
        return self._context

    async def _reset_connection(self):
        """Drop stale browser/context references without killing Chrome."""
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
        self._browser = None
        self._context = None

    async def new_page(self, url: str | None = None) -> Page:
        ctx = await self.connect()
        page = await ctx.new_page()
        if url:
            await page.goto(url, wait_until="domcontentloaded")
        return page

    async def open_tiktok(self) -> Page:
        """Find existing TikTok Creative Studio tab, or open a new one."""
        ctx = await self.connect()
        for page in ctx.pages:
            if "ads.tiktok.com/creative" in page.url:
                logger.info("Reusing existing TikTok tab: %s", page.url)
                await self._setup_download_behavior(page)
                return page
        logger.info("No TikTok tab found, opening new one")
        page = await self.new_page(TIKTOK_CREATIVE_URL)
        await self._setup_download_behavior(page)
        return page

    async def _setup_download_behavior(self, page: Page):
        """Configure Chrome to download files to our downloads directory via CDP.

        Uses both Browser-level and Page-level setDownloadBehavior for maximum
        reliability with externally-launched Chrome instances.
        """
        try:
            DOWNLOADS_DIR.mkdir(exist_ok=True)
            dl_path = str(DOWNLOADS_DIR.resolve())
            cdp = await page.context.new_cdp_session(page)

            # Browser-level: affects all pages, more reliable for attached browsers
            try:
                await cdp.send("Browser.setDownloadBehavior", {
                    "behavior": "allow",
                    "downloadPath": dl_path,
                })
                logger.info("CDP Browser.setDownloadBehavior set to %s", dl_path)
            except Exception:
                pass

            # Page-level fallback
            await cdp.send("Page.setDownloadBehavior", {
                "behavior": "allow",
                "downloadPath": dl_path,
            })
            logger.info("CDP Page.setDownloadBehavior set to %s", dl_path)
        except Exception as e:
            logger.warning("Failed to set CDP download behavior: %s", e)

    async def close(self):
        if self._browser:
            await self._browser.close()
            self._browser = None
            self._context = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None


browser_manager = BrowserManager()
