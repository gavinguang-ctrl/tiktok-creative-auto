from __future__ import annotations

from pydantic import BaseModel


class InputData(BaseModel):
    product_name: str = ""
    product_price: str = ""
    product_details: str = ""
    selling_points: str = ""
    product_link: str = ""
    country: str = ""
    language: str = ""
    subtitle_enabled: bool = True
    category: str = ""
    trend_source: str = "top_ads"  # top_ads | templates | tiktok_trends
    video_count: int = 0  # 0 = loop all tabs until exhausted
    start_trend_index: int = 0
    image_paths: list[str] = []
    video_paths: list[str] = []
    custom_prompt: str = ""


class HistoryItem(BaseModel):
    id: str
    time: str
    favorite: bool = False
    prompt: str = ""  # the rendered/edited prompt used at submit time
    # form fields (mirror of InputData, kept flat for the frontend)
    product_name: str = ""
    product_price: str = ""
    product_details: str = ""
    selling_points: str = ""
    product_link: str = ""
    country: str = ""
    language: str = ""
    subtitle_enabled: bool = True
    category: str = ""
    trend_source: str = "top_ads"
    video_count: int = 0
    start_trend_index: int = 0
    image_paths: list[str] = []
    video_paths: list[str] = []
    custom_prompt: str = ""


class TaskStatus(BaseModel):
    task_id: str
    status: str  # queued, pending, running, completed, failed, stopped
    name: str = ""  # display name (product name + time)
    current_step: int = 0
    total_steps: int = 0
    current_video: int = 0
    total_videos: int = 1
    message: str = ""
    result_paths: list[str] = []
