import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageSegment
from nonebot.plugin import get_plugin
from PIL import Image

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(driver="~none")

if get_plugin("nonebot_plugin_rollpig_plus") is None:
    nonebot.load_plugin("nonebot_plugin_rollpig_plus")

from nonebot_plugin_rollpig_plus import help_card_renderer
from nonebot_plugin_rollpig_plus.handlers import control


class HelpCardRendererTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        help_card_renderer.clear_help_card_caches()

    def tearDown(self) -> None:
        help_card_renderer.clear_help_card_caches()

    async def test_render_three_roles_heights_and_cache_reuse(self):
        member_png = await help_card_renderer.render_help_card_image(
            role="member",
            pig_count=241,
            ex_variant_count=64,
            plugin_version="0.16.0",
        )
        admin_png = await help_card_renderer.render_help_card_image(
            role="group_admin",
            pig_count=241,
            ex_variant_count=64,
            plugin_version="0.16.0",
        )
        maint_png = await help_card_renderer.render_help_card_image(
            role="maintainer",
            pig_count=241,
            ex_variant_count=64,
            plugin_version="0.16.0",
        )

        with (
            Image.open(io.BytesIO(member_png)) as m_img,
            Image.open(io.BytesIO(admin_png)) as a_img,
            Image.open(io.BytesIO(maint_png)) as s_img,
        ):
            self.assertEqual(m_img.width, help_card_renderer.CARD_WIDTH)
            self.assertEqual(a_img.width, help_card_renderer.CARD_WIDTH)
            self.assertEqual(s_img.width, help_card_renderer.CARD_WIDTH)
            self.assertLess(m_img.height, a_img.height)
            self.assertLess(a_img.height, s_img.height)

        # 相同参数应直接命中进程内缓存，不重复调用同步绘制。
        with patch.object(
            help_card_renderer,
            "_render_help_card_sync",
            side_effect=AssertionError("should hit memory cache"),
        ):
            cached_png = await help_card_renderer.render_help_card_image(
                role="member",
                pig_count=241,
                ex_variant_count=64,
                plugin_version="0.16.0",
            )
        self.assertEqual(cached_png, member_png)

        # 当 EX 差分档数为 0 时，缓存键隔离且正常生成。
        no_ex_png = await help_card_renderer.render_help_card_image(
            role="member",
            pig_count=241,
            ex_variant_count=0,
            plugin_version="0.16.0",
        )
        self.assertNotEqual(no_ex_png, member_png)

    def test_fallback_text_order_and_role_isolation(self):
        member_text = help_card_renderer.build_help_fallback_text(
            role="member", pig_count=241, ex_variant_count=0, plugin_version="0.16.0",
        )
        self.assertIn("猪圈手册", member_text)
        self.assertNotIn("档 EX 差分", member_text)
        self.assertNotIn("群管理", member_text)
        self.assertNotIn("强行点火", member_text)

        admin_text = help_card_renderer.build_help_fallback_text(
            role="group_admin", pig_count=241, ex_variant_count=64, plugin_version="0.16.0",
        )
        self.assertIn("含 64 档 EX 差分", admin_text)
        self.assertIn("群管理（仅群主与管理员可用）", admin_text)
        self.assertNotIn("强行点火", admin_text)
        # 管理板块位于新手小贴士之前。
        self.assertLess(admin_text.index("群管理"), admin_text.index("新手小贴士"))

        maint_text = help_card_renderer.build_help_fallback_text(
            role="maintainer", pig_count=241, ex_variant_count=64, plugin_version="0.16.0",
        )
        self.assertIn("管理与维护", maint_text)
        self.assertIn("强行点火", maint_text)
        self.assertIn("同步小猪资源", maint_text)
        self.assertLess(maint_text.index("管理与维护"), maint_text.index("新手小贴士"))


class HelpCommandRoleRoutingTests(unittest.IsolatedAsyncioTestCase):
    def _make_group_event(self, *, user_id: int, role: str) -> GroupMessageEvent:
        return GroupMessageEvent.model_validate(
            {
                "time": 1700000000,
                "self_id": 999999,
                "post_type": "message",
                "sub_type": "normal",
                "user_id": user_id,
                "group_id": 10001,
                "message_type": "group",
                "message_id": 42,
                "message": [{"type": "text", "data": {"text": "小猪帮助"}}],
                "raw_message": "小猪帮助",
                "font": 0,
                "sender": {"user_id": user_id, "nickname": "测试群友", "role": role},
            }
        )

    def test_resolve_help_role_by_sender_identity(self):
        member_event = self._make_group_event(user_id=1001, role="member")
        admin_event = self._make_group_event(user_id=1002, role="admin")
        owner_event = self._make_group_event(user_id=1003, role="owner")
        super_event = self._make_group_event(user_id=1004, role="member")
        private_event = SimpleNamespace(user_id=1001, message_id=1)

        with patch.object(control, "is_superuser_user", side_effect=lambda uid: uid == "1004"):
            self.assertEqual(control._resolve_help_role(member_event), "member")
            self.assertEqual(control._resolve_help_role(admin_event), "group_admin")
            self.assertEqual(control._resolve_help_role(owner_event), "group_admin")
            self.assertEqual(control._resolve_help_role(super_event), "maintainer")
            self.assertEqual(control._resolve_help_role(private_event), "member")

    async def test_help_handler_renders_image_and_falls_back_on_error(self):
        handler = control.cmd_help.handlers[0].call
        admin_event = self._make_group_event(user_id=1002, role="admin")

        with (
            patch.object(control, "is_superuser_user", return_value=False),
            patch.object(control, "render_help_card_image", AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfake")) as mock_render,
            patch.object(control.cmd_help, "finish", AsyncMock()) as mock_finish,
            patch("nonebot_plugin_rollpig_plus.helpers.is_group_rollpig_enabled", return_value=True),
            patch("nonebot_plugin_rollpig_plus.helpers.schedule_opportunistic_delivery"),
        ):
            await handler(event=admin_event)

        self.assertEqual(mock_render.await_args.kwargs["role"], "group_admin")
        sent_msg = mock_finish.await_args.args[0]
        self.assertTrue(any(seg.type == "image" for seg in sent_msg))

        # 渲染失败时回退为对应角色的文字手册。
        with (
            patch.object(control, "is_superuser_user", return_value=False),
            patch.object(control, "render_help_card_image", AsyncMock(side_effect=RuntimeError("pillow boom"))),
            patch.object(control.cmd_help, "finish", AsyncMock()) as mock_finish,
            patch("nonebot_plugin_rollpig_plus.helpers.is_group_rollpig_enabled", return_value=True),
            patch("nonebot_plugin_rollpig_plus.helpers.schedule_opportunistic_delivery"),
        ):
            await handler(event=admin_event)

        fallback_msg = mock_finish.await_args.args[0].extract_plain_text()
        self.assertIn("猪圈手册", fallback_msg)
        self.assertIn("群管理", fallback_msg)
        self.assertNotIn("强行点火", fallback_msg)


if __name__ == "__main__":
    unittest.main()
