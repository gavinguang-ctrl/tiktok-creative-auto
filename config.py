from __future__ import annotations

from pathlib import Path

BASE_DIR = Path(__file__).parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
UPLOADS_DIR = BASE_DIR / "uploads"
DATA_DIR = BASE_DIR / "data"
SUBCATEGORIES_FILE = DATA_DIR / "subcategories.json"

CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CDP_PORT = 9222
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"

TIKTOK_CREATIVE_URL = "https://ads.tiktok.com/creative/creativestudio/chat"
HISTORY_URL = "https://ads.tiktok.com/creative/creativestudio/create/history"
PRODUCT_CREATE_URL = "https://ads.tiktok.com/creative/creativestudio/create/products/create"

STEP_RETRY_COUNT = 3
STEP_RETRY_DELAYS = [1.0, 3.0, 5.0]

# --- Image upload thresholds ---
IMAGE_UPLOAD_TOTAL_TIMEOUT_S = 20
IMAGE_UPLOAD_GRACE_S = 8
IMAGE_UPLOAD_STUCK_S = 6  # after grace, start removing stuck images

# --- Stuck detection for video generation ---
# Page is considered DEAD only when both signals stop:
#   - DOM main area unchanged AND no reply button present, for this many seconds.
STUCK_DOM_IDLE_DEAD_S = 300   # 5 min with no progress whatsoever = dead
SINGLE_CONV_BUDGET_S = 420    # 7 min budget per conversation advance

# --- History page download loop ---
HISTORY_POLL_INTERVAL_S = 60
HISTORY_MAX_WAIT_S = 5400     # 90 min max wait

SELECTORS = {
    "new_chat": (
        'text="开启新对话", text="+ 开启新对话", button:has-text("开启新对话"), '
        'text="New chat", text="+ New chat", button:has-text("New chat"), '
        'text="New Chat", text="Start new chat", button:has-text("New conversation")'
    ),
    "chat_input": '[contenteditable="true"], textarea[placeholder], .chat-input',
    "tiktok_trend_btn": (
        'ks-button-1-1-11:has-text("TikTok"), ks-button-1-1-11:has-text("趋势"), '
        'ks-button-1-1-11:has-text("Trend"), ks-button-1-1-11:has-text("trend")'
    ),
    "trend_items": '.trend-item, [data-testid="trend-item"], .trend-list-item',
    "send_button": 'button[aria-label*="send"], button[type="submit"]',
}

DEFAULT_CATEGORIES = [
    "家居用品",
    "美妆个护",
    "服装及配饰",
    "健康",
    "家电",
    "运动与户外活动",
    "应用",
    "美食",
]

# 趋势来源 tab 定义及循环顺序
TREND_TABS = ["top_ads", "templates", "tiktok_trends"]

# Tab 中文映射（用于前端显示和 modal 内 tab 点击）
TAB_LABELS = {
    "top_ads": "Top ads",
    "templates": "Templates",
    "tiktok_trends": "TikTok trends",
}


def get_tab_rotation(start: str) -> list[str]:
    """Return tab order starting from the given tab."""
    if start not in TREND_TABS:
        start = "top_ads"
    idx = TREND_TABS.index(start)
    return TREND_TABS[idx:] + TREND_TABS[:idx]

# 前端"售卖国家"到 TikTok 趋势 modal 地区下拉值的映射
COUNTRY_TO_REGION = {
    "越南": ["Vietnam", "Viet Nam", "越南"],
    "泰国": ["Thailand", "泰国"],
    "马来西亚": ["Malaysia", "马来西亚"],
    "菲律宾": ["Philippines", "菲律宾"],
    "印尼": ["Indonesia", "印度尼西亚", "印尼"],
    "美国": ["United States", "USA", "美国"],
    "英国": ["United Kingdom", "UK", "英国"],
}
