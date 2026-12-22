import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.plugin import get_plugin
from PIL import Image

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(driver="~none")

if get_plugin("nonebot_plugin_rollpig_plus") is None:
    nonebot.load_plugin("nonebot_plugin_rollpig_plus")

from nonebot_plugin_rollpig_plus import card_renderer, helpers, resource_manager


class PigCreditsResolutionTests(unittest.TestCase):
    def test_plain_pig_without_credits_is_empty(self):
        info = card_renderer.resolve_pig_card_credits(
            {"id": "pig", "name": "猪", "description": "普通小猪", "analysis": "普通分析"},
        )
        self.assertTrue(info.is_empty)
        self.assertFalse(info.has_footer)

    def test_base_credit_combinations_and_handle_normalization(self):
        idea_only = card_renderer.resolve_pig_card_credits(
            {"id": "a", "credits": {"idea": "@@阿白"}},
        )
        self.assertEqual(idea_only.kicker, "社区投稿小猪")
        self.assertEqual(idea_only.segments, ("Idea by @阿白",))

        both = card_renderer.resolve_pig_card_credits(
            {"id": "b", "credits": {"idea": "阿白", "art": "@Felis"}},
        )
        self.assertEqual(both.kicker, "社区投稿小猪")
        self.assertEqual(both.segments, ("Idea by @阿白", "Art by @Felis"))

        same = card_renderer.resolve_pig_card_credits(
            {"id": "c", "credits": {"idea": "@小明", "art": "小明"}},
        )
        self.assertEqual(same.segments, ("Idea & Art by @小明",))

        co_creators = card_renderer.resolve_pig_card_credits(
            {"id": "d", "credits": {"idea": ["阿白", "@小黑", "阿白"], "art": ["Felis", "猫猫"]}},
        )
        self.assertEqual(co_creators.segments, ("Idea by @阿白 & @小黑", "Art by @Felis & @猫猫"))

    def test_ex_variant_credits_for_community_and_official_pigs(self):
        community_pig = {
            "id": "peach-pig",
            "credits": {"idea": "阿白", "art": "Felis", "ex": {"2": "画师B"}},
        }
        base_info = card_renderer.resolve_pig_card_credits(community_pig, applied_ex_level=0)
        self.assertEqual(base_info.segments, ("Idea by @阿白", "Art by @Felis"))

        ex2_info = card_renderer.resolve_pig_card_credits(
            community_pig,
            applied_ex_level=2,
            image_applied_level=2,
        )
        self.assertEqual(ex2_info.kicker, "社区投稿小猪")
        self.assertEqual(ex2_info.segments, ("Idea by @阿白", "EX2 Art by @画师B"))

        # EX5 仅替换文案、仍沿用 EX2 立绘时，应继续署名 EX2 画师。
        ex5_inherited = card_renderer.resolve_pig_card_credits(
            community_pig,
            applied_ex_level=5,
            image_applied_level=2,
        )
        self.assertEqual(ex5_inherited.segments, ("Idea by @阿白", "EX2 Art by @画师B"))

        official_ex_only = {"id": "astro-pig", "credits": {"ex": {"2": "画师B"}}}
        self.assertTrue(
            card_renderer.resolve_pig_card_credits(official_ex_only, applied_ex_level=0).is_empty
        )
        ex_only_info = card_renderer.resolve_pig_card_credits(
            official_ex_only,
            applied_ex_level=2,
            image_applied_level=2,
        )
        self.assertEqual(ex_only_info.kicker, "社区投稿 EX2 形态")
        self.assertEqual(ex_only_info.segments, ("Art by @画师B",))


class PigCreditsRenderTests(unittest.IsolatedAsyncioTestCase):
    async def test_render_draws_footer_only_and_isolates_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            avatar_path = tmp_path / "peach.png"
            Image.new("RGBA", (240, 240), (255, 210, 224, 255)).save(avatar_path, format="PNG")
            pig = {
                "id": "peach-pig",
                "name": "黄桃奶猪",
                "description": "黄桃的来源，浑身散发着甜甜的罐头果香",
                "analysis": "你就像一颗泡在糖水里的饱满黄桃，外表软糯温柔，内心藏着满满的治愈能量。" * 3,
                "credits": {
                    "idea": "超级无敌爱吃糖水黄桃罐头的布丁猫",
                    "art": "Felis_Illustration_Studio",
                },
            }
            credit_info = card_renderer.resolve_pig_card_credits(pig)

            with patch.object(card_renderer, "CARD_CACHE_DIR", tmp_path / "cache"):
                credited = await card_renderer.render_pig_card_image(
                    pig,
                    avatar_path,
                    credit_info=credit_info,
                )
                plain = await card_renderer.render_pig_card_image(
                    pig,
                    avatar_path,
                    credit_info=None,
                )

            self.assertEqual(credited.image_format, "png")
            self.assertNotEqual(credited.data, plain.data)

            with Image.open(io.BytesIO(credited.data)) as img:
                self.assertEqual(img.size, (800, 800))
                # 右上角不绘制任何角标，保持纯白。
                top_right_crop = img.crop((650, 24, 772, 64))
                self.assertTrue(all(px == (255, 255, 255) for px in top_right_crop.get_flattened_data()))

                # 底部落款区应绘制双行署名内容。
                footer_crop = img.crop((100, 705, 700, 785))
                self.assertTrue(any(px != (255, 255, 255) for px in footer_crop.get_flattened_data()))

    async def test_send_rendered_pig_credits_switch_and_ex_fallback(self):
        pig = {
            "id": "peach-pig",
            "name": "黄桃奶猪",
            "description": "基础描述",
            "analysis": "基础分析",
            "credits": {"idea": "阿白", "art": "Felis", "ex": {"2": "画师B"}},
        }
        base_img = Path("base.png")
        ex_img = Path("ex2.png")
        appearance = resource_manager.ResolvedPigAppearance(
            pig_data=dict(pig),
            image_path=ex_img,
            base_image_path=base_img,
            requested_level=2,
            applied_level=2,
            resource_version="test",
            image_applied_level=2,
        )
        fake_result = card_renderer.PigCardRenderResult(
            data=b"\x89PNG\r\n\x1a\nfake",
            image_format="png",
            renderer="pillow",
            analysis_font_size=28,
            analysis_lines=2,
            emoji_enabled=False,
        )
        matcher = SimpleNamespace(finish=AsyncMock(), send=AsyncMock())
        event = SimpleNamespace(message_id=1)

        captured: list[dict] = []

        async def flaky_render(pig_data, image_file, **kwargs):
            captured.append({"image_file": image_file, "credit_info": kwargs.get("credit_info")})
            if image_file == ex_img:
                raise card_renderer.PigCardImageLoadError("broken ex image")
            return fake_result

        with (
            patch.object(helpers.pig_resource_manager, "resolve_pig_appearance", return_value=appearance),
            patch.object(helpers, "render_pig_card_image", side_effect=flaky_render),
        ):
            await helpers.send_rendered_pig(matcher, event, pig, ex_level=2, show_credits=True)

        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["credit_info"].segments, ("Idea by @阿白", "EX2 Art by @画师B"))
        # EX 图片加载失败回退基础图后，署名也同步回退基础画师。
        self.assertEqual(captured[1]["credit_info"].segments, ("Idea by @阿白", "Art by @Felis"))

        # 烤猪等动态结果卡（show_credits=False）不应传入署名。
        with (
            patch.object(helpers.pig_resource_manager, "resolve_pig_appearance", return_value=appearance),
            patch.object(helpers, "render_pig_card_image", AsyncMock(return_value=fake_result)) as mock_render,
        ):
            await helpers.send_rendered_pig(matcher, event, pig, ex_level=0, show_credits=False)
        self.assertNotIn("credit_info", mock_render.await_args.kwargs)


if __name__ == "__main__":
    unittest.main()
