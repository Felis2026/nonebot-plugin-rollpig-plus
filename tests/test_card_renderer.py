from __future__ import annotations

import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from test_ex_variants import card_module


class PigArtworkCornersTests(unittest.TestCase):
    def test_draw_preserves_source_alpha_and_all_corners(self):
        with (
            Image.new("RGBA", card_module.CANVAS_SIZE, "white") as canvas,
            Image.new("RGBA", (card_module.AVATAR_SIZE,) * 2, (200, 40, 60, 255)) as avatar,
        ):
            avatar.putpixel((0, 0), (200, 40, 60, 0))
            avatar.putpixel((239, 0), (200, 40, 60, 128))
            source_bytes = avatar.tobytes()
            x = (canvas.width - avatar.width) // 2
            y = 30
            card_module._draw_avatar(canvas, avatar, y)
            self.assertEqual(canvas.getpixel((x, y)), (255, 255, 255, 255))
            self.assertEqual(canvas.getpixel((x + 239, y)), (227, 147, 157, 255))
            for dx in (0, 239):
                self.assertEqual(canvas.getpixel((x + dx, y + 239)), (200, 40, 60, 255))
            self.assertEqual(avatar.tobytes(), source_bytes)

    def test_png_keeps_opaque_artwork_corners(self):
        self._check_encoded_corners("PNG", [(220, 30, 50)])

    def test_gif_keeps_artwork_corners_in_every_frame(self):
        self._check_encoded_corners("GIF", [(220, 30, 50), (30, 50, 220)])

    def _check_encoded_corners(self, image_format: str, colors: list[tuple[int, int, int]]):
        """核对最终 PNG 或 GIF 每帧的立绘四角，覆盖编码与调色板流程。"""

        pig = {"name": "测试猪", "description": "立绘四角", "analysis": "保留完整图片。"}
        with tempfile.TemporaryDirectory() as temporary:
            image_file = Path(temporary) / f"pig.{image_format.lower()}"
            frames = [Image.new("RGB", (240, 240), color) for color in colors]
            try:
                frames[0].save(
                    image_file,
                    format=image_format,
                    **({"save_all": True, "append_images": frames[1:], "duration": 100, "loop": 0}
                       if image_format == "GIF" else {}),
                )
            finally:
                for frame in frames:
                    frame.close()
            prepared = card_module._prepare_card_without_avatar(pig)
            y = prepared.avatar_y
            prepared.canvas.close()
            result = card_module._render_pig_card_image_sync(pig, image_file, cache_final_card=False)
            with Image.open(BytesIO(result.data)) as output:
                self.assertEqual(output.n_frames, len(colors))
                for index, expected in enumerate(colors):
                    output.seek(index)
                    with output.convert("RGB") as frame:
                        for dx, dy in ((0, 0), (239, 0), (0, 239), (239, 239)):
                            pixel = frame.getpixel((280 + dx, y + dy))
                            self.assertTrue(all(abs(a - b) <= 5 for a, b in zip(pixel, expected)))

    def test_cache_key_does_not_reuse_rounded_card_version(self):
        pig = {"name": "测试猪"}
        current_key = card_module._fixed_card_cache_key(pig, None)
        with patch.object(card_module, "CARD_CACHE_VERSION", 4):
            rounded_key = card_module._fixed_card_cache_key(pig, None)
        self.assertNotEqual(current_key, rounded_key)


class PigCardTypographyTests(unittest.TestCase):
    def test_kinsoku_and_orphan_prevention_eliminate_bad_breaks(self):
        with Image.new("RGBA", card_module.CANVAS_SIZE, "white") as canvas:
            draw = ImageDraw.Draw(canvas)
            font = card_module._load_font(28)

            apple_text = (
                "你追求精致与品位，享受他人羡慕的目光，却偶尔也会在"
                "一堆光鲜亮丽的物质中，感到一丝难以言说的空虚与焦虑。"
            )
            apple_lines, apple_ends = card_module._wrap_paragraphs_by_width(
                draw, apple_text, font, card_module.ANALYSIS_CONTENT_WIDTH,
            )
            self.assertGreaterEqual(len(apple_lines), 2)
            self.assertEqual(apple_ends[-1], True)
            self.assertTrue(all(not flag for flag in apple_ends[:-1]))
            for line in apple_lines[1:]:
                self.assertNotIn(line[0], card_module.NO_LINE_START_CHARS)
            self.assertGreaterEqual(len(apple_lines[-1]), 4)

            delivery_text = (
                "你是猪圈里的标准快递件——贴着「易碎」标签，印着「此面朝上」，"
                "从发货到签收全程不保证完好无损。虽然外表只是一个平平无奇的纸箱，"
                "但里面装的是一颗等待被拆开的真心。"
            )
            delivery_lines = card_module._wrap_text_by_width(
                draw, delivery_text, font, card_module.ANALYSIS_CONTENT_WIDTH,
            )
            for line in delivery_lines[:-1]:
                self.assertNotIn(line[-1], card_module.NO_LINE_END_CHARS)
            for line in delivery_lines[1:]:
                self.assertNotIn(line[0], card_module.NO_LINE_START_CHARS)

    def test_explicit_paragraphs_mark_each_paragraph_end(self):
        with Image.new("RGBA", card_module.CANVAS_SIZE, "white") as canvas:
            draw = ImageDraw.Draw(canvas)
            font = card_module._load_font(28)
            multi = (
                "第一段测试文本需要足够长，用来验证折行后的第一行会参与两端对齐而末行保持左对齐。\n"
                "第二段短句。"
            )
            lines, ends = card_module._wrap_paragraphs_by_width(
                draw, multi, font, card_module.ANALYSIS_CONTENT_WIDTH,
            )
            self.assertGreaterEqual(len(lines), 3)
            self.assertEqual(lines[-1], "第二段短句。")
            self.assertTrue(ends[-1])
            self.assertTrue(ends[-2])
            self.assertFalse(ends[0])

    def test_multiline_last_line_is_left_aligned_and_single_line_centered(self):
        apple_pig = {
            "name": "苹果猪",
            "description": "贵就是好",
            "analysis": (
                "你追求精致与品位，享受他人羡慕的目光，却偶尔也会在"
                "一堆光鲜亮丽的物质中，感到一丝难以言说的空虚与焦虑。"
            ),
        }
        prepared = card_module._prepare_card_without_avatar(apple_pig)
        try:
            self.assertEqual(len(prepared.layout.analysis_lines), 3)
            # 推算第 3 行（末行）纵向坐标，核验文字落在左侧而非右侧。
            y_analysis = (
                prepared.avatar_y
                + card_module.AVATAR_SIZE
                + card_module.NAME_MARGIN_TOP
                + card_module.NAME_LINE_HEIGHT
                + card_module.DESC_MARGIN_TOP
                + card_module.DESC_LINE_HEIGHT
                + card_module.ANALYSIS_MARGIN_TOP
            )
            y_last = y_analysis + 2 * prepared.layout.analysis_line_height
            lh = prepared.layout.analysis_line_height
            left_band = prepared.canvas.crop((55, y_last, 260, y_last + lh))
            right_band = prepared.canvas.crop((520, y_last, 745, y_last + lh))
            self.assertTrue(any(px[:3] != (255, 255, 255) for px in left_band.get_flattened_data()))
            self.assertTrue(all(px[:3] == (255, 255, 255) for px in right_band.get_flattened_data()))

            # 第 1 行应做两端对齐，右侧边缘接近 x=740 也应有文字像素。
            first_right_band = prepared.canvas.crop((680, y_analysis, 745, y_analysis + lh))
            self.assertTrue(any(px[:3] != (255, 255, 255) for px in first_right_band.get_flattened_data()))
        finally:
            prepared.canvas.close()

        # 单行短文案应水平居中，左侧边距区保持纯白。
        short_pig = {"name": "短猪", "description": "很短", "analysis": "保留完整图片。"}
        short_prepared = card_module._prepare_card_without_avatar(short_pig)
        try:
            self.assertEqual(len(short_prepared.layout.analysis_lines), 1)
            y_only = (
                short_prepared.avatar_y
                + card_module.AVATAR_SIZE
                + card_module.NAME_MARGIN_TOP
                + card_module.NAME_LINE_HEIGHT
                + card_module.DESC_MARGIN_TOP
                + card_module.DESC_LINE_HEIGHT
                + card_module.ANALYSIS_MARGIN_TOP
            )
            left_margin = short_prepared.canvas.crop((55, y_only, 200, y_only + short_prepared.layout.analysis_line_height))
            center_band = short_prepared.canvas.crop((300, y_only, 500, y_only + short_prepared.layout.analysis_line_height))
            self.assertTrue(all(px[:3] == (255, 255, 255) for px in left_margin.get_flattened_data()))
            self.assertTrue(any(px[:3] != (255, 255, 255) for px in center_band.get_flattened_data()))
        finally:
            short_prepared.canvas.close()

    def test_emoji_in_justified_multiline_analysis_renders_cleanly(self):
        emoji_pig = {
            "name": "开心猪",
            "description": "每日好心情",
            "analysis": (
                "你是一只走到哪儿都自带BGM的快乐小猪🐷，哪怕遇到刮风下雨也会哼着歌踩水坑🎵，"
                "总能把平凡的一天过成值得珍藏的小确幸。"
            ),
        }
        prepared = card_module._prepare_card_without_avatar(emoji_pig)
        try:
            self.assertGreaterEqual(len(prepared.layout.analysis_lines), 3)
            self.assertTrue(prepared.emoji_enabled)
            y_analysis = (
                prepared.avatar_y
                + card_module.AVATAR_SIZE
                + card_module.NAME_MARGIN_TOP
                + card_module.NAME_LINE_HEIGHT
                + card_module.DESC_MARGIN_TOP
                + card_module.DESC_LINE_HEIGHT
                + card_module.ANALYSIS_MARGIN_TOP
            )
            lh = prepared.layout.analysis_line_height
            # 第 1 行两端对齐中的 🐷 粉色像素垂直中心必须落在第 1 行行高内，不得掉到第 2 行。
            pink_ys = [
                y
                for y in range(y_analysis, y_analysis + lh * 2)
                for x in range(40, 760)
                if (px := prepared.canvas.getpixel((x, y)))[0] > 235 and px[1] < 200 and px[2] < 200
            ]
            self.assertTrue(pink_ys)
            emoji_center_y = (min(pink_ys) + max(pink_ys)) / 2.0
            line1_center_y = y_analysis + lh / 2.0
            self.assertLessEqual(abs(emoji_center_y - line1_center_y), 6.0)
        finally:
            prepared.canvas.close()

    def test_emoji_spans_preserve_bmp_typography_and_keep_common_unqualified_emoji(self):
        # 常规 BMP 排版符号及显式文本变体 (\ufe0e) 不应被误判为彩色贴图。
        for plain_symbol in ("♦", "♠", "♣", "♥", "©", "®", "™", "↔", "♂", "♀", "♥︎", "❤︎"):
            with self.subTest(plain_symbol=plain_symbol):
                self.assertEqual(card_module._emoji_spans(f"测试{plain_symbol}文本"), ())

        # 标准 Emoji、ZWJ、keycap、SMP 无 FE0F (🛡)、高频 BMP 无 FE0F (❤/☺) 与 ♪ 映射均应命中。
        for rendered_emoji in ("🐖", "❤️", "❤", "🛡", "🛡️", "☺", "👨‍👩‍👧‍👦", "🏳️‍🌈", "#️⃣", "♪"):
            with self.subTest(rendered_emoji=rendered_emoji):
                spans = card_module._emoji_spans(f"前{rendered_emoji}后")
                self.assertEqual(spans, ((1, 1 + len(rendered_emoji)),))

    def test_pure_emoji_and_mixed_emoji_share_vertical_center(self):
        font = card_module._load_font(28)
        with (
            Image.new("RGBA", (320, 100), (255, 255, 255, 255)) as mixed_canvas,
            Image.new("RGBA", (320, 100), (255, 255, 255, 255)) as pure_canvas,
        ):
            card_module.draw_text_with_emoji(
                mixed_canvas,
                ImageDraw.Draw(mixed_canvas),
                (20, 30),
                "大🐷测试",
                font=font,
                fill=(40, 40, 40, 255),
                anchor="la",
            )
            card_module.draw_text_with_emoji(
                pure_canvas,
                ImageDraw.Draw(pure_canvas),
                (20, 30),
                "🐷",
                font=font,
                fill=(40, 40, 40, 255),
                anchor="la",
            )
            mixed_pink_ys = [
                y
                for y in range(mixed_canvas.height)
                for x in range(mixed_canvas.width)
                if (px := mixed_canvas.getpixel((x, y)))[0] > 235 and px[1] < 200 and px[2] < 200
            ]
            pure_pink_ys = [
                y
                for y in range(pure_canvas.height)
                for x in range(pure_canvas.width)
                if (px := pure_canvas.getpixel((x, y)))[0] > 235 and px[1] < 200 and px[2] < 200
            ]
            self.assertTrue(mixed_pink_ys)
            self.assertTrue(pure_pink_ys)
            self.assertEqual(
                (min(mixed_pink_ys), max(mixed_pink_ys)),
                (min(pure_pink_ys), max(pure_pink_ys)),
            )

    def test_catalog_pure_emoji_name_stays_centered_at_mm_anchor(self):
        from nonebot_plugin_rollpig_plus import catalog_pillow_renderer as catalog_module

        res_dir = card_module.RESOURCE_DIR
        renderer = catalog_module.CatalogRenderer(
            res_dir / "catalog_base.jpg",
            res_dir / "fonts" / "SourceHanSansSC-Medium.otf",
            scale_factor=2.0,
        )
        font = renderer._font(15)
        with Image.new("RGBA", (240, 120), (255, 255, 255, 255)) as canvas:
            renderer._draw_text(
                canvas,
                (120, 60),
                "🐷",
                font=font,
                fill=(85, 73, 127, 255),
                anchor="mm",
            )
            pink_ys = [
                y
                for y in range(canvas.height)
                for x in range(canvas.width)
                if (px := canvas.getpixel((x, y)))[0] > 235 and px[1] < 200 and px[2] < 200
            ]
            self.assertTrue(pink_ys)
            emoji_center_y = (min(pink_ys) + max(pink_ys)) / 2.0
            self.assertLessEqual(abs(emoji_center_y - 60.0), 4.0)

    def test_single_line_primitives_flatten_newlines_and_report_missing_emoji_accurately(self):
        font = card_module._load_font(24)
        with Image.new("RGBA", (280, 90), (255, 255, 255, 255)) as canvas:
            # 含换行符的未清洗昵称在 anchor="lt" 下也不应抛多行锚点异常。
            card_module.draw_text_with_emoji(
                canvas,
                ImageDraw.Draw(canvas),
                (16, 20),
                "大\n🐷\r\n测试",
                font=font,
                fill=(40, 40, 40, 255),
                anchor="lt",
            )
            self.assertEqual(
                card_module.measure_text_with_emoji("大\n🐷\r\n测试", font),
                card_module.measure_text_with_emoji("大 🐷 测试", font),
            )

        # 图包缺图时应降级普通文字并将 emoji_enabled 置为 False。
        source = card_module.get_noto_emoji_source()
        self.assertIsNotNone(source)
        with patch.object(source, "has_emoji", return_value=False), patch.object(source, "get_emoji", return_value=None):
            prepared = card_module._prepare_card_without_avatar(
                {"name": "测试猪", "description": "缺图回退", "analysis": "测试🐷回退普通字体。"}
            )
            try:
                self.assertFalse(prepared.emoji_enabled)
            finally:
                prepared.canvas.close()


if __name__ == "__main__":
    unittest.main()
