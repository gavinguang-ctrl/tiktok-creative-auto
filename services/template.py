from __future__ import annotations

from models.schemas import InputData

DEFAULT_TEMPLATE = """根据此 TikTok 趋势的灵感，根据以下提供的产品信息、参考图片和视频风格，为我的商品制作广告：
商品名称：{product_name}
售卖价格：{product_price}
商品详情：{product_details}
商品卖点：{selling_points}
产品链接：{product_link}
售卖国家：{country}
售卖语言：{language}
其中
1、素材与风格参考
1）产品图片： 我已上传产品图片，请务必以此为准。
2）参考视频： 请参考我提供的趋势视频，模仿其风格。
2、制作要求：
1）尺寸与比例： 必须严格遵循我提供的产品图片中的尺寸比例，比如人物手部与产品的相对大小，确保真实感，切勿随意修改。包装和产品外观和规格要严格参考上传的包装和产品图片，严禁新增其他额外的包装和产品样式。
2）语言与字幕： 视频的口播/旁白必须使用我上面写到的售卖语言，并配上准确、地道的同语言字幕。{subtitle_note}
视频目标： 视频的整体节奏和叙事逻辑以突出卖点和激发购买欲为目标，力求成为爆款视频。
3）引导进直播间：视频文案或口播中，一定要包含引导用户点击tiktok屏幕右侧头像区域，引导用户进入正在直播的直播间（参考直播间高光视频引导作用）
4）人脸处理：上传的图片中人脸或许有马赛克或者贴图遮挡，但生成视频绝对不要参考上传图片中的人脸部分。生成视频中的人脸必须无任何参考图中的马赛克或者遮挡。
5）穆斯林国家特殊处理：如选择穆斯林国家，如马来西亚和印尼，生成视频中的女性需头戴当地常见的女性头巾。"""


def get_template() -> str:
    """Return the active template: user-saved one if present, else default."""
    from services import store
    saved = store.load_template()
    return saved if saved else DEFAULT_TEMPLATE


def render_prompt(data: InputData) -> str:
    subtitle_note = "" if data.subtitle_enabled else "\n注意：本视频不需要字幕。"
    template = get_template()
    values = {
        "product_name": data.product_name,
        "product_price": data.product_price,
        "product_details": data.product_details,
        "selling_points": data.selling_points,
        "product_link": data.product_link or "无",
        "country": data.country,
        "language": data.language,
        "subtitle_note": subtitle_note,
    }
    try:
        return template.format(**values)
    except (KeyError, ValueError, IndexError):
        # User-edited template may contain stray braces or unknown placeholders.
        # Fall back to literal token replacement so it never crashes the run.
        out = template
        for k, v in values.items():
            out = out.replace("{" + k + "}", str(v))
        return out

