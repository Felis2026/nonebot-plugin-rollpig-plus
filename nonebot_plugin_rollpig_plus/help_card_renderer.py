from __future__ import annotations

import asyncio
import re
import threading
from collections import OrderedDict
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version as distribution_version
from io import BytesIO
from pathlib import Path
from typing import Literal

from nonebot.log import logger
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .card_renderer import load_truetype_font

HelpCardRole = Literal["member", "group_admin", "maintainer"]

PACKAGE_DIR = Path(__file__).parent
RESOURCE_DIR = PACKAGE_DIR / "resource"
YESTERDAY_CARD_DIR = RESOURCE_DIR / "yesterday_card"
BUILTIN_HERO_IMAGE = RESOURCE_DIR / "image" / "study-pig.png"
FONT_DISPLAY_PATH = RESOURCE_DIR / "fonts" / "ZCOOLKuaiLe-Regular.ttf"
FONT_BODY_PATH = RESOURCE_DIR / "fonts" / "SourceHanSansSC-Medium.otf"
FALLBACK_PLUGIN_VERSION = "0.16.0"

CARD_WIDTH = 960
SUPERSAMPLE = 2
HELP_CACHE_MAX_ENTRIES = 6

# ================================ 配色常量 ================================ #
# 基于 Radix Pink / Mauve / Purple 浅色语义色阶组织层次。

C_CARD_BG = (255, 255, 255, 254)
C_CARD_BORDER = (242, 198, 218, 255)
C_DIVIDER = (249, 229, 238, 255)
C_INK = (45, 34, 42, 255)
C_INK_SUB = (108, 92, 104, 255)
C_INK_MUTED = (146, 128, 140, 255)
C_PINK_ACCENT = (198, 45, 114, 255)
C_PILL_BG = (254, 235, 243, 255)
C_PILL_BORDER = (245, 198, 219, 255)
C_ALIAS_BG = (248, 244, 247, 255)
C_ALIAS_BORDER = (232, 224, 230, 255)
C_TIPS_BG = (255, 244, 249, 255)
C_EXTRA_CELL_BG = (255, 250, 252, 255)
C_MAINT_BG = (244, 238, 252, 255)
C_MAINT_BORDER = (218, 198, 240, 255)
C_MAINT_DIVIDER = (240, 231, 248, 255)
C_MAINT_TEXT = (122, 62, 174, 255)


# ================================ 手册条目定义 ================================ #

DAILY_SECTION_TITLE = "每日抽猪与收藏"
DAILY_ROWS: tuple[tuple[str, str, str], ...] = (
    ("今日小猪", "猪来", "抽取今天的命运小猪，自动解锁图鉴并累积 EX 等级"),
    ("小猪图鉴 [页码]", "", "生成图片版完整图鉴，支持翻页查看收集进度"),
    ("我的猪圈", "我的小猪", "查看已解锁数量、最高 EX 与重复连抽保底"),
    ("昨日小猪", "", "生成昨天的个人回顾卡，重温抽取与被烤经历"),
    ("本周小猪", "", "生成近 7 天抽过的小猪合照长图"),
    ("明日小猪", "", "提前占卜明天的小猪运势"),
)

ROAST_SECTION_TITLE = "烤群友与合围"
ROAST_ROWS: tuple[tuple[str, str, str], ...] = (
    ("烤群友 @目标", "可回复或前置@", "把群友的小猪烤成美食，目标未抽猪时自动转为预约"),
    ("随机烤群友", "随机烤猪", "从今日已抽猪的群友里随机挑一位开烤"),
    ("加急生火 @目标", "", "每日一次强力模式，打受保护目标计 2 点火力"),
    ("回复「加入 / 加急」", "", "在预约或保护合围通知下回复即可一起添柴"),
    ("今日烤猪", "", "把自己今天抽到的小猪做成美食"),
    ("烤箱续火", "烤箱补货", "活跃玩家发起群投票，恢复本群普通烧烤次数"),
)

EXTRA_SECTION_TITLE = "群报、找图与投稿"
EXTRA_ROWS: tuple[tuple[str, str, str], ...] = (
    ("猪圈日报", "", "查看本群最近一期已封版的日报卡"),
    ("随机小猪 [数量]", "", "随机看 1～10 张来自 PigHub 的猪图"),
    ("找猪 关键词", "搜猪", "按关键词从 PigHub 模糊搜索猪图"),
    ("小猪投稿", "投稿小猪", "获取投稿站地址，提交创意、完整小猪或 EX 差分"),
)

GROUP_ADMIN_ROWS: tuple[tuple[str, str, str], ...] = (
    ("小猪日报 开启", "每日总结设置", "开启本群每日猪圈日报定时推送"),
    ("小猪日报 关闭", "rollpig日报", "关闭本群定时推送，不影响群友主动发「猪圈日报」"),
    ("小猪日报 状态", "", "查看本群当前日报定时推送开关状态"),
)

MAINTAINER_ROWS: tuple[tuple[str, str, str, bool], ...] = (
    ("小猪日报 开启/关闭/状态", "可指定群号", "控制本群或指定群的日报定时推送开关", False),
    ("强行点火 @目标", "可回复目标", "突破保护并强制烤成，支持接管已满员等待队列", True),
    ("同步小猪资源", "刷新小猪图鉴", "按文件增量核对并同步最新资源包", True),
    ("全量同步小猪资源", "", "跳过本地复用，重新校验并全量拉取资源包", True),
)

TIPS_ROWS: tuple[tuple[str, str], ...] = (
    ("EX 成长与保底", "重复抽到同一只猪会提升 EX 等级（最高 Lv.5，部分解锁新立绘与文案），同时提高下次出新猪概率。"),
    ("每日保护合围", "单日被烤多次次日可获保护券（Lv.3 起步），需多人添柴或加急凑齐火力才可开炉。"),
    ("烤猪加餐奖励", "普通烤群友或普通预约成功，每日首次可为自己的今日小猪加餐涨 EX 进度。"),
)


# ================================ 缓存与版本工具 ================================ #

_help_cache_lock = threading.RLock()
_help_image_cache: OrderedDict[tuple[object, ...], bytes] = OrderedDict()
_help_render_tasks_lock = asyncio.Lock()
_help_render_tasks: dict[tuple[object, ...], asyncio.Task[bytes]] = {}
_PYPROJECT_VERSION_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"\s*$', re.M)


def _scale(value: float) -> int:
    return int(round(value * SUPERSAMPLE))


@lru_cache(maxsize=16)
def _load_display_font(logical_size: int) -> ImageFont.ImageFont:
    return load_truetype_font(FONT_DISPLAY_PATH, max(12, _scale(logical_size)))


@lru_cache(maxsize=24)
def _load_body_font(logical_size: int) -> ImageFont.ImageFont:
    return load_truetype_font(FONT_BODY_PATH, max(12, _scale(logical_size)))


@lru_cache(maxsize=1)
def get_plugin_version_label() -> str:
    """获取当前插件版本号；优先读取已安装发行版元数据，源码直跑时回退 pyproject.toml。"""

    try:
        installed = distribution_version("nonebot-plugin-rollpig-plus").strip()
        if installed:
            return installed
    except PackageNotFoundError:
        pass

    pyproject = PACKAGE_DIR.parent / "pyproject.toml"
    try:
        if pyproject.is_file():
            match = _PYPROJECT_VERSION_RE.search(pyproject.read_text(encoding="utf-8"))
            if match and match.group(1).strip():
                return match.group(1).strip()
    except OSError:
        pass
    return FALLBACK_PLUGIN_VERSION


def _hero_signature(hero_image_path: Path | None) -> tuple[str, int, int]:
    """为封面小猪立绘生成轻量文件签名，用于资源更新后自动失效帮助图缓存。"""

    if hero_image_path is None:
        return ("", 0, 0)
    try:
        stat = hero_image_path.stat()
        return (str(hero_image_path.resolve()), stat.st_size, stat.st_mtime_ns)
    except OSError:
        return (str(hero_image_path), 0, 0)


def clear_help_card_caches() -> None:
    """清空帮助卡片内存缓存与字体缓存。"""

    with _help_cache_lock:
        _help_image_cache.clear()
    _load_display_font.cache_clear()
    _load_body_font.cache_clear()
    get_plugin_version_label.cache_clear()


async def shutdown_help_card_renderer() -> None:
    """等待在途帮助卡片渲染结束后释放进程内缓存。"""

    async with _help_render_tasks_lock:
        tasks = list(_help_render_tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    clear_help_card_caches()


# ================================ 绘制基础原语 ================================ #


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    font: ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
) -> None:
    """按实际字形包围盒在目标矩形内光学居中绘制单行文本。"""

    x1, y1, x2, y2 = box
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    tx = x1 + (x2 - x1 - text_w) / 2 - bbox[0]
    ty = y1 + (y2 - y1 - text_h) / 2 - bbox[1]
    draw.text((round(tx), round(ty)), text, font=font, fill=fill)


def _draw_left_vcenter_text(
    draw: ImageDraw.ImageDraw,
    x: int,
    y1: int,
    y2: int,
    text: str,
    font: ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
) -> None:
    """在指定垂直区间内左对齐并光学居中绘制单行文本。"""

    bbox = draw.textbbox((0, 0), text, font=font)
    text_h = bbox[3] - bbox[1]
    ty = y1 + (y2 - y1 - text_h) / 2 - bbox[1]
    draw.text((x - bbox[0], round(ty)), text, font=font, fill=fill)


def _draw_soft_card(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    fill: tuple[int, int, int, int] = C_CARD_BG,
    border: tuple[int, int, int, int] = C_CARD_BORDER,
    radius: int = 24,
) -> None:
    """绘制带轻柔粉白投影与 0.5px 细边框（2x 画布下为 1px）的圆角卡片。"""

    margin = 24
    shadow = Image.new("RGBA", (_scale(w + margin * 2), _scale(h + margin * 2)), (0, 0, 0, 0))
    try:
        ImageDraw.Draw(shadow).rounded_rectangle(
            (_scale(margin), _scale(margin + 3), _scale(w + margin), _scale(h + margin + 3)),
            radius=_scale(radius),
            fill=(214, 134, 170, 18),
        )
        blurred = shadow.filter(ImageFilter.GaussianBlur(radius=_scale(7)))
        try:
            canvas.alpha_composite(blurred, (_scale(x - margin), _scale(y - margin)))
        finally:
            blurred.close()
    finally:
        shadow.close()

    draw.rounded_rectangle(
        (_scale(x), _scale(y), _scale(x + w), _scale(y + h)),
        radius=_scale(radius),
        fill=fill,
        outline=border,
        width=1,
    )


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    logical_height: int,
    text: str,
    font: ImageFont.ImageFont,
    *,
    bg: tuple[int, int, int, int] = C_PILL_BG,
    border: tuple[int, int, int, int] | None = C_PILL_BORDER,
    fg: tuple[int, int, int, int] = C_PINK_ACCENT,
    pad_x: int = 12,
    radius: int = 12,
) -> int:
    """绘制圆角胶囊并返回其缩放后的总像素宽度。"""

    text_w = int(round(draw.textlength(text, font=font)))
    pill_w = text_w + _scale(pad_x * 2)
    pill_h = _scale(logical_height)
    draw.rounded_rectangle(
        (x, y, x + pill_w, y + pill_h),
        radius=_scale(radius),
        fill=bg,
        outline=border,
        width=1 if border is not None else 0,
    )
    _draw_centered_text(draw, (x, y, x + pill_w, y + pill_h), text, font, fg)
    return pill_w


def _paste_contained(
    canvas: Image.Image,
    image_path: Path | None,
    box: tuple[int, int, int, int],
    *,
    opacity: float = 1.0,
) -> None:
    """按比例缩放并居中合成内置图标或小猪立绘，缺失或损坏时静默跳过。"""

    if image_path is None or not image_path.is_file():
        return
    x1, y1, x2, y2 = box
    try:
        with Image.open(image_path) as raw:
            if getattr(raw, "is_animated", False):
                raw.seek(0)
            rgba = raw.convert("RGBA")
        try:
            fitted = ImageOps.contain(rgba, (x2 - x1, y2 - y1), Image.Resampling.LANCZOS)
            try:
                if opacity < 1.0:
                    alpha = fitted.getchannel("A").point(lambda p: int(p * opacity))
                    fitted.putalpha(alpha)
                px = x1 + (x2 - x1 - fitted.width) // 2
                py = y1 + (y2 - y1 - fitted.height) // 2
                canvas.alpha_composite(fitted, (px, py))
            finally:
                fitted.close()
        finally:
            rgba.close()
    except Exception as error:
        logger.debug(f"RollPig 帮助卡片图标合成跳过: path={image_path}, error={error}")


# ================================ 帮助卡片渲染 ================================ #


def _render_help_card_sync(
    *,
    role: HelpCardRole,
    pig_count: int,
    ex_variant_count: int,
    plugin_version: str,
    hero_image_path: Path | None,
) -> bytes:
    """同步绘制奶油粉风格「猪圈手册」一图流并返回优化后的 PNG 字节。"""

    pad_x = 38
    card_w = CARD_WIDTH - pad_x * 2
    gap = 18
    top_pad = 30
    bottom_pad = 30

    header_h = 140
    sec_daily_h = 62 + len(DAILY_ROWS) * 52 + 10
    sec_roast_h = 62 + len(ROAST_ROWS) * 52 + 10
    sec_extra_h = 62 + 2 * 78 + 12 + 18
    sec_tips_h = 56 + len(TIPS_ROWS) * 46 + 10

    sec_admin_h = 0
    if role == "group_admin":
        sec_admin_h = 62 + len(GROUP_ADMIN_ROWS) * 52 + 10
    elif role == "maintainer":
        sec_admin_h = 62 + len(MAINTAINER_ROWS) * 52 + 10

    total_h = (
        top_pad
        + header_h
        + gap
        + sec_daily_h
        + gap
        + sec_roast_h
        + gap
        + sec_extra_h
        + (gap + sec_admin_h if sec_admin_h else 0)
        + gap
        + sec_tips_h
        + bottom_pad
    )

    canvas = Image.new("RGBA", (_scale(CARD_WIDTH), _scale(total_h)), (255, 250, 252, 255))
    try:
        draw = ImageDraw.Draw(canvas)
        for py in range(_scale(total_h)):
            ratio = py / max(1, _scale(total_h) - 1)
            draw.line(
                (0, py, _scale(CARD_WIDTH), py),
                fill=(255, int(round(250 - 7 * ratio)), int(round(252 - 5 * ratio)), 255),
            )

        y = top_pad

        # 顶部横幅：大标题 + 动态状态胶囊 + 右侧捧书小猪
        _draw_soft_card(canvas, draw, pad_x, y, card_w, header_h, fill=(255, 255, 255, 252), radius=26)
        draw.text((_scale(pad_x + 34), _scale(y + 26)), "猪圈手册", font=_load_display_font(44), fill=C_INK)

        meta_pills: list[tuple[str, tuple[int, int, int, int], tuple[int, int, int, int], tuple[int, int, int, int]]] = [
            (f"已收录 {max(0, int(pig_count))} 只小猪", C_PILL_BG, C_PILL_BORDER, C_PINK_ACCENT),
        ]
        if ex_variant_count > 0:
            meta_pills.append((f"含 {int(ex_variant_count)} 档 EX 差分", C_PILL_BG, C_PILL_BORDER, C_PINK_ACCENT))
        meta_pills.append((f"RollPig Plus v{plugin_version}", C_ALIAS_BG, C_ALIAS_BORDER, C_INK_SUB))

        bx = _scale(pad_x + 36)
        meta_font = _load_body_font(14)
        for text, bg, border, fg in meta_pills:
            pill_w = _draw_pill(draw, bx, _scale(y + 88), 30, text, meta_font, bg=bg, border=border, fg=fg, pad_x=13, radius=15)
            bx += pill_w + _scale(10)

        _paste_contained(
            canvas,
            YESTERDAY_CARD_DIR / "decor" / "sparkle_gold_small.png",
            (_scale(pad_x + card_w - 196), _scale(y + 14), _scale(pad_x + card_w - 170), _scale(y + 40)),
            opacity=0.85,
        )
        _paste_contained(
            canvas,
            YESTERDAY_CARD_DIR / "decor" / "sparkle_pink.png",
            (_scale(pad_x + card_w - 44), _scale(y + 92), _scale(pad_x + card_w - 20), _scale(y + 116)),
            opacity=0.8,
        )
        hero_target = hero_image_path if (hero_image_path and hero_image_path.is_file()) else BUILTIN_HERO_IMAGE
        _paste_contained(
            canvas,
            hero_target,
            (_scale(pad_x + card_w - 174), _scale(y + 10), _scale(pad_x + card_w - 26), _scale(y + 132)),
        )
        y += header_h + gap

        cmd_font = _load_body_font(16)
        alias_font = _load_body_font(13)
        desc_font = _load_body_font(16)
        section_font = _load_display_font(25)

        def draw_list_section(
            title: str,
            rows: tuple[tuple[str, str, str], ...],
            icon_path: Path,
            sec_h: int,
            *,
            cmd_col_w: int = 252,
            header_badges: tuple[tuple[str, tuple[int, int, int, int], tuple[int, int, int, int], tuple[int, int, int, int]], ...] = (),
        ) -> None:
            nonlocal y
            _draw_soft_card(canvas, draw, pad_x, y, card_w, sec_h, radius=24)
            _paste_contained(canvas, icon_path, (_scale(pad_x + 26), _scale(y + 18), _scale(pad_x + 56), _scale(y + 48)))
            title_x = _scale(pad_x + 66)
            draw.text((title_x, _scale(y + 19)), title, font=section_font, fill=C_INK)

            if header_badges:
                badge_x = title_x + int(round(draw.textlength(title, font=section_font))) + _scale(14)
                badge_font = _load_body_font(13)
                for btext, bbg, bbd, bfg in header_badges:
                    bw = _draw_pill(draw, badge_x, _scale(y + 20), 24, btext, badge_font, bg=bbg, border=bbd, fg=bfg, pad_x=10, radius=12)
                    badge_x += bw + _scale(8)

            draw.line((_scale(pad_x + 26), _scale(y + 58), _scale(pad_x + card_w - 26), _scale(y + 58)), fill=C_DIVIDER, width=1)

            ry = y + 62
            for idx, (cmd, alias, desc) in enumerate(rows):
                row_y1 = _scale(ry)
                row_y2 = _scale(ry + 52)
                if idx > 0:
                    draw.line((_scale(pad_x + 26), row_y1, _scale(pad_x + card_w - 26), row_y1), fill=C_DIVIDER, width=1)
                px1 = _scale(pad_x + 26)
                pw = _draw_pill(draw, px1, row_y1 + (_scale(52) - _scale(32)) // 2, 32, cmd, cmd_font, pad_x=12, radius=12)
                if alias:
                    _draw_pill(
                        draw,
                        px1 + pw + _scale(8),
                        row_y1 + (_scale(52) - _scale(24)) // 2,
                        24,
                        alias,
                        alias_font,
                        bg=C_ALIAS_BG,
                        border=None,
                        fg=C_INK_MUTED,
                        pad_x=8,
                        radius=8,
                    )
                _draw_left_vcenter_text(draw, _scale(pad_x + 26 + cmd_col_w + 16), row_y1, row_y2, desc, desc_font, C_INK)
                ry += 52
            y += sec_h + gap

        # 板块 1：每日抽猪与收藏
        draw_list_section(DAILY_SECTION_TITLE, DAILY_ROWS, YESTERDAY_CARD_DIR / "pig@4x.png", sec_daily_h)

        # 板块 2：烤群友与合围
        draw_list_section(ROAST_SECTION_TITLE, ROAST_ROWS, YESTERDAY_CARD_DIR / "flame@4x.png", sec_roast_h)

        # 板块 3：群报、找图与投稿（2x2 网格）
        _draw_soft_card(canvas, draw, pad_x, y, card_w, sec_extra_h, radius=24)
        _paste_contained(canvas, YESTERDAY_CARD_DIR / "header_book@4x.png", (_scale(pad_x + 26), _scale(y + 18), _scale(pad_x + 56), _scale(y + 48)))
        draw.text((_scale(pad_x + 66), _scale(y + 19)), EXTRA_SECTION_TITLE, font=section_font, fill=C_INK)
        draw.line((_scale(pad_x + 26), _scale(y + 58), _scale(pad_x + card_w - 26), _scale(y + 58)), fill=C_DIVIDER, width=1)

        grid_x = pad_x + 24
        grid_y = y + 70
        cell_gap = 12
        cell_w = (card_w - 48 - cell_gap) // 2
        cell_h = 78
        extra_desc_font = _load_body_font(15)
        for idx, (cmd, alias, desc) in enumerate(EXTRA_ROWS):
            row_idx, col_idx = divmod(idx, 2)
            cx = grid_x + col_idx * (cell_w + cell_gap)
            cy = grid_y + row_idx * (cell_h + cell_gap)
            draw.rounded_rectangle(
                (_scale(cx), _scale(cy), _scale(cx + cell_w), _scale(cy + cell_h)),
                radius=_scale(14),
                fill=C_EXTRA_CELL_BG,
                outline=C_DIVIDER,
                width=1,
            )
            px1 = _scale(cx + 14)
            pw = _draw_pill(draw, px1, _scale(cy + 11), 28, cmd, cmd_font, pad_x=10, radius=10)
            if alias:
                _draw_pill(
                    draw,
                    px1 + pw + _scale(8),
                    _scale(cy + 14),
                    22,
                    alias,
                    alias_font,
                    bg=C_ALIAS_BG,
                    border=None,
                    fg=C_INK_MUTED,
                    pad_x=7,
                    radius=7,
                )
            draw.text((_scale(cx + 16), _scale(cy + 47)), desc, font=extra_desc_font, fill=C_INK_SUB)
        y += sec_extra_h + gap

        # 板块 4（按权限动态插入，位于新手小贴士之前）
        if role == "group_admin":
            draw_list_section(
                "群管理",
                GROUP_ADMIN_ROWS,
                YESTERDAY_CARD_DIR / "shield@4x.png",
                sec_admin_h,
                cmd_col_w=278,
                header_badges=(("仅群主与管理员可用", C_PILL_BG, C_PILL_BORDER, C_PINK_ACCENT),),
            )
        elif role == "maintainer":
            _draw_soft_card(canvas, draw, pad_x, y, card_w, sec_admin_h, border=C_MAINT_BORDER, radius=24)
            _paste_contained(canvas, YESTERDAY_CARD_DIR / "shield@4x.png", (_scale(pad_x + 26), _scale(y + 17), _scale(pad_x + 56), _scale(y + 47)))
            title_x = _scale(pad_x + 66)
            draw.text((title_x, _scale(y + 19)), "管理与维护", font=section_font, fill=C_INK)

            # 标题右侧放置与下方命令胶囊同色的权限图例小标
            badge_x = title_x + int(round(draw.textlength("管理与维护", font=section_font))) + _scale(14)
            badge_font = _load_body_font(13)
            bw1 = _draw_pill(draw, badge_x, _scale(y + 20), 24, "群主与管理员", badge_font, bg=C_PILL_BG, border=C_PILL_BORDER, fg=C_PINK_ACCENT, pad_x=10, radius=12)
            _draw_pill(draw, badge_x + bw1 + _scale(8), _scale(y + 20), 24, "仅 SUPERUSER", badge_font, bg=C_MAINT_BG, border=C_MAINT_BORDER, fg=C_MAINT_TEXT, pad_x=10, radius=12)

            draw.line((_scale(pad_x + 26), _scale(y + 58), _scale(pad_x + card_w - 26), _scale(y + 58)), fill=C_MAINT_DIVIDER, width=1)
            ry = y + 62
            for idx, (cmd, alias, desc, is_maint) in enumerate(MAINTAINER_ROWS):
                row_y1 = _scale(ry)
                row_y2 = _scale(ry + 52)
                if idx > 0:
                    draw.line((_scale(pad_x + 26), row_y1, _scale(pad_x + card_w - 26), row_y1), fill=C_MAINT_DIVIDER, width=1)
                px1 = _scale(pad_x + 26)
                pw = _draw_pill(
                    draw,
                    px1,
                    row_y1 + (_scale(52) - _scale(32)) // 2,
                    32,
                    cmd,
                    cmd_font,
                    bg=C_MAINT_BG if is_maint else C_PILL_BG,
                    border=C_MAINT_BORDER if is_maint else C_PILL_BORDER,
                    fg=C_MAINT_TEXT if is_maint else C_PINK_ACCENT,
                    pad_x=12,
                    radius=12,
                )
                if alias:
                    _draw_pill(
                        draw,
                        px1 + pw + _scale(8),
                        row_y1 + (_scale(52) - _scale(24)) // 2,
                        24,
                        alias,
                        alias_font,
                        bg=C_ALIAS_BG,
                        border=None,
                        fg=C_INK_MUTED,
                        pad_x=8,
                        radius=8,
                    )
                _draw_left_vcenter_text(draw, _scale(pad_x + 26 + 318 + 16), row_y1, row_y2, desc, desc_font, C_INK)
                ry += 52
            y += sec_admin_h + gap

        # 底部：新手小贴士
        _draw_soft_card(canvas, draw, pad_x, y, card_w, sec_tips_h, fill=C_TIPS_BG, border=C_CARD_BORDER, radius=24)
        _paste_contained(canvas, YESTERDAY_CARD_DIR / "sparkle@4x.png", (_scale(pad_x + 26), _scale(y + 15), _scale(pad_x + 54), _scale(y + 43)))
        draw.text((_scale(pad_x + 64), _scale(y + 16)), "新手小贴士", font=_load_display_font(23), fill=C_PINK_ACCENT)
        draw.line((_scale(pad_x + 26), _scale(y + 54), _scale(pad_x + card_w - 26), _scale(y + 54)), fill=C_DIVIDER, width=1)

        tip_font = _load_body_font(15)
        ty = y + 56
        for idx, (tip_title, tip_body) in enumerate(TIPS_ROWS):
            row_y1 = _scale(ty)
            row_y2 = _scale(ty + 46)
            if idx > 0:
                draw.line((_scale(pad_x + 26), row_y1, _scale(pad_x + card_w - 26), row_y1), fill=C_DIVIDER, width=1)
            _draw_pill(
                draw,
                _scale(pad_x + 26),
                row_y1 + (_scale(46) - _scale(28)) // 2,
                28,
                tip_title,
                tip_font,
                bg=(255, 255, 255, 255),
                border=C_PILL_BORDER,
                fg=C_PINK_ACCENT,
                pad_x=11,
                radius=10,
            )
            _draw_left_vcenter_text(draw, _scale(pad_x + 174), row_y1, row_y2, tip_body, tip_font, C_INK_SUB)
            ty += 46

        resized = canvas.resize((CARD_WIDTH, total_h), Image.Resampling.LANCZOS)
        try:
            rgb = resized.convert("RGB")
            try:
                output = BytesIO()
                rgb.save(output, format="PNG", optimize=True)
                return output.getvalue()
            finally:
                rgb.close()
        finally:
            resized.close()
    finally:
        canvas.close()


# ================================ 对外异步入口与文字降级 ================================ #


async def render_help_card_image(
    *,
    role: HelpCardRole = "member",
    pig_count: int = 0,
    ex_variant_count: int = 0,
    plugin_version: str | None = None,
    hero_image_path: Path | None = None,
) -> bytes:
    """异步渲染「猪圈手册」一图流卡片，按角色与当前资源摘要复用内存缓存。"""

    resolved_version = (plugin_version or get_plugin_version_label()).strip() or FALLBACK_PLUGIN_VERSION
    resolved_hero = hero_image_path if (hero_image_path and hero_image_path.is_file()) else BUILTIN_HERO_IMAGE
    cache_key = (
        role,
        max(0, int(pig_count)),
        max(0, int(ex_variant_count)),
        resolved_version,
        _hero_signature(resolved_hero),
    )

    with _help_cache_lock:
        cached = _help_image_cache.get(cache_key)
        if cached is not None:
            _help_image_cache.move_to_end(cache_key)
            return cached

    async with _help_render_tasks_lock:
        task = _help_render_tasks.get(cache_key)
        if task is None:
            task = asyncio.create_task(
                _render_and_cache_help_card(
                    cache_key,
                    role=role,
                    pig_count=pig_count,
                    ex_variant_count=ex_variant_count,
                    plugin_version=resolved_version,
                    hero_image_path=resolved_hero,
                )
            )
            _help_render_tasks[cache_key] = task

    return await asyncio.shield(task)


async def _render_and_cache_help_card(
    cache_key: tuple[object, ...],
    *,
    role: HelpCardRole,
    pig_count: int,
    ex_variant_count: int,
    plugin_version: str,
    hero_image_path: Path | None,
) -> bytes:
    try:
        data = await asyncio.to_thread(
            _render_help_card_sync,
            role=role,
            pig_count=pig_count,
            ex_variant_count=ex_variant_count,
            plugin_version=plugin_version,
            hero_image_path=hero_image_path,
        )
        with _help_cache_lock:
            _help_image_cache[cache_key] = data
            _help_image_cache.move_to_end(cache_key)
            while len(_help_image_cache) > HELP_CACHE_MAX_ENTRIES:
                _help_image_cache.popitem(last=False)
        return data
    finally:
        current_task = asyncio.current_task()
        async with _help_render_tasks_lock:
            if _help_render_tasks.get(cache_key) is current_task:
                _help_render_tasks.pop(cache_key, None)


def build_help_fallback_text(
    *,
    role: HelpCardRole = "member",
    pig_count: int = 0,
    ex_variant_count: int = 0,
    plugin_version: str | None = None,
) -> str:
    """图片渲染失败时的精简文字版「猪圈手册」，按角色附带对应管理条目。"""

    resolved_version = (plugin_version or get_plugin_version_label()).strip() or FALLBACK_PLUGIN_VERSION
    header_parts = [f"已收录 {max(0, int(pig_count))} 只小猪"]
    if ex_variant_count > 0:
        header_parts.append(f"含 {int(ex_variant_count)} 档 EX 差分")
    header_parts.append(f"RollPig Plus v{resolved_version}")

    lines: list[str] = ["猪圈手册", "，".join(header_parts)]

    def append_section(title: str, rows: tuple[tuple[str, str, str], ...]) -> None:
        lines.append("")
        lines.append(f"【{title}】")
        for cmd, alias, desc in rows:
            alias_text = f"（{alias}）" if alias else ""
            lines.append(f"- {cmd}{alias_text}：{desc}")

    append_section(DAILY_SECTION_TITLE, DAILY_ROWS)
    append_section(ROAST_SECTION_TITLE, ROAST_ROWS)
    append_section(EXTRA_SECTION_TITLE, EXTRA_ROWS)

    if role == "group_admin":
        append_section("群管理（仅群主与管理员可用）", GROUP_ADMIN_ROWS)
    elif role == "maintainer":
        lines.append("")
        lines.append("【管理与维护（群主与管理员 / 仅 SUPERUSER）】")
        for cmd, alias, desc, is_maint in MAINTAINER_ROWS:
            alias_text = f"（{alias}）" if alias else ""
            perm = "[仅 SUPERUSER] " if is_maint else "[群管] "
            lines.append(f"- {perm}{cmd}{alias_text}：{desc}")

    lines.append("")
    lines.append("【新手小贴士】")
    for tip_title, tip_body in TIPS_ROWS:
        lines.append(f"- {tip_title}：{tip_body}")
    return "\n".join(lines)
