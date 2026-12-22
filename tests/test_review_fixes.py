from __future__ import annotations

import asyncio
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from nonebot.plugin import get_plugin
from PIL import Image, ImageDraw

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(driver="~none")
if get_plugin("nonebot_plugin_rollpig_plus") is None:
    if nonebot.load_plugin("nonebot_plugin_rollpig_plus") is None:
        raise RuntimeError("failed to load nonebot_plugin_rollpig_plus for tests")

from nonebot_plugin_rollpig_plus import (
    card_renderer,
    catalog_pillow_renderer,
    catalog_renderer,
    daily_protection,
    data_manager as data_manager_module,
    helpers,
    jobs,
    reservation_delivery,
    roast_flow,
    roast_manager as roast_manager_module,
    runtime,
    yesterday_card_renderer,
)
from nonebot_plugin_rollpig_plus.daily_report import (
    normalize_daily_events,
    select_headline,
    select_timeline,
)
from nonebot_plugin_rollpig_plus.daily_report_card_renderer import create_daily_report_card_renderer
from nonebot_plugin_rollpig_plus.data_manager import LocalStoreUnavailableError, PigDataManager
from nonebot_plugin_rollpig_plus.roast_flow import RoastFoodMissingError
from nonebot_plugin_rollpig_plus.store.cloud import CloudStore, CloudStoreError
from nonebot_plugin_rollpig_plus.store.models import (
    CatalogSnapshot,
    DailyEventQueryResult,
    DailyFeedResult,
    DailyRollSnapshot,
    DrawState,
)
from nonebot_plugin_rollpig_plus.yesterday_recap import build_yesterday_recap


class LocalDataSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_write_protection_rejects_before_mutating_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_file = Path(tmp_dir) / "pig_data.json"
            with patch.object(data_manager_module, "DATA_FILE", data_file):
                manager = PigDataManager()
                manager._load_failed = True

                with self.assertRaises(LocalStoreUnavailableError):
                    await manager.get_or_create_today_pig("u1", "pig", date_str="2026-10-28", group_id="100")

                self.assertEqual(manager.get_today_pig("u1"), None)
                self.assertEqual(manager.data["history"], {})
                self.assertEqual(manager.data["collection"], {})

    def test_sync_readers_never_mutate_data_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_file = Path(tmp_dir) / "pig_data.json"
            with patch.object(data_manager_module, "DATA_FILE", data_file):
                manager = PigDataManager()
                manager.data = {"history": {}, "collection": {}, "usage": {}, "group_rolls": {}}
                before = repr(manager.data)

                self.assertEqual(manager.get_group_active_user_ids("100", "2026-10-28"), set())
                self.assertEqual(manager.get_draw_state("u1").pig_ids, [])
                self.assertFalse(manager.has_owned_roast_reservations("bot-1", "2026-10-28"))
                self.assertTrue(manager.check_roast_usage("u1")[0])
                self.assertTrue(manager.check_force_roast_usage("u1"))
                self.assertEqual(repr(manager.data), before)

    async def test_historical_daily_protection_keeps_daily_level_after_manual_grant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_file = Path(tmp_dir) / "pig_data.json"
            with (
                patch.object(data_manager_module, "DATA_FILE", data_file),
                patch.object(data_manager_module, "rollpig_date_str", return_value="2026-10-28"),
            ):
                manager = PigDataManager()
                manager.data.setdefault("protected", {}).setdefault("2026-10-28", {})["100"] = ["2001"]
                manager.data.setdefault("protection_details", {}).setdefault("2026-10-28", {}).setdefault("100", {})[
                    "2001"
                ] = {"base_level": 2, "consecutive_days": 2}
                await manager.grant_protection("100", "2001", 5, "2026-10-28")

                daily_level = await manager.get_protection_base_level("100", "2001", "2026-10-28", daily_only=True)
                self.assertEqual(daily_level, 2)


class YesterdayRecapProtectionDateTests(unittest.IsolatedAsyncioTestCase):
    async def test_aftereffect_checks_target_date_plus_one_even_across_midnight(self) -> None:
        snapshot = DailyRollSnapshot(
            date_str="2026-10-27",
            pig_id="pig",
            is_new_pig=True,
            previous_copies=0,
            copies_after_roll=1,
            collection_size_after_roll=1,
        )
        recap_store = SimpleNamespace(
            get_daily_roll_snapshot=AsyncMock(return_value=snapshot),
            query_daily_events=AsyncMock(return_value=DailyEventQueryResult((), True)),
            get_protection_base_level=AsyncMock(return_value=3),
        )
        # 即使当前业务日期已经跨到 2026-10-29，查询 2026-10-27 回顾仍应检查 2026-10-28 的保护。
        with patch("nonebot_plugin_rollpig_plus.yesterday_recap.rollpig_date_str", return_value="2026-10-29"):
            recap = await build_yesterday_recap(
                "user",
                group_id="100",
                date_str="2026-10-27",
                recap_store=recap_store,
            )

        self.assertTrue(recap.aftereffect_text)
        recap_store.get_protection_base_level.assert_awaited_once_with(
            "100", "user", "2026-10-28", daily_only=True
        )


class DailyReportAndProtectionFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_push_enabled_group_without_bot_falls_back_to_protection_settlement(self) -> None:
        mocked_store = SimpleNamespace(
            get_active_group_ids=AsyncMock(return_value={"100"}),
            query_daily_events=AsyncMock(),
            replace_group_protections=AsyncMock(),
            claim_daily_report_deliveries=AsyncMock(),
        )
        settle_mock = AsyncMock()
        with (
            patch.object(jobs, "store", mocked_store),
            patch.object(jobs, "rollpig_date_str", return_value="2026-10-28"),
            patch.object(jobs.random, "randint", return_value=0),
            patch.object(jobs.asyncio, "sleep", new=AsyncMock()),
            patch.object(jobs, "is_group_rollpig_enabled", return_value=True),
            patch.object(jobs, "is_daily_report_enabled", return_value=True),
            patch.object(jobs, "resolve_daily_report_bots", new=AsyncMock(return_value={})),
            patch.object(jobs, "settle_daily_protections_safely", new=settle_mock),
        ):
            await jobs.daily_report_job()

        settle_mock.assert_awaited_once()
        self.assertEqual(settle_mock.await_args.args[0], ["100"])

    async def test_transient_group_checker_error_does_not_delete_recovery_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "recovery.json"
            queue = daily_protection.ProtectionRecoveryQueue(path)
            now = dt.datetime(2026, 10, 28, 0, 5, tzinfo=runtime.ROLLPIG_TIMEZONE)
            await queue.enqueue(
                "100",
                "2026-10-27",
                "2026-10-28",
                "2026-10-27T23:45:00+08:00",
                protected_ids=["victim"],
            )
            mocked_store = SimpleNamespace(
                query_daily_events=AsyncMock(),
                replace_group_protections=AsyncMock(),
            )

            def broken_checker(_group_id: str) -> bool:
                raise RuntimeError("console db offline")

            previous_checker = runtime._group_enable_checker
            runtime.set_group_enable_checker(broken_checker)
            try:
                await queue.run_due(mocked_store, now=now + dt.timedelta(seconds=60))
            finally:
                runtime.set_group_enable_checker(previous_checker)

            mocked_store.replace_group_protections.assert_not_awaited()
            self.assertEqual(list(queue._records.keys()), [("2026-10-27", "100")])


class ReservationDeliveryRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        reservation_delivery._owned_bot_ids.clear()
        reservation_delivery._retryable_bot_ids.clear()
        reservation_delivery._last_check_by_bot.clear()
        reservation_delivery._tasks_by_bot.clear()
        reservation_delivery._owner_generation_by_bot.clear()
        reservation_delivery._pending_force_bots.clear()

    async def test_new_registration_during_check_is_not_discarded_and_cold_start_runs(self) -> None:
        reservation_delivery.register_owned_reservation("bot-1")

        async def fake_deliver(bot_id: str):
            reservation_delivery.register_owned_reservation(bot_id)
            return SimpleNamespace(has_owned=False)

        with (
            patch.object(reservation_delivery.time, "monotonic", return_value=12.0),
            patch("nonebot_plugin_rollpig_plus.reservation_flow.deliver_ready_reservations", side_effect=fake_deliver),
        ):
            await reservation_delivery._deliver_if_due("bot-1")

        self.assertIn("bot-1", reservation_delivery._owned_bot_ids)

    async def test_force_wakeup_while_inflight_schedules_followup(self) -> None:
        reservation_delivery.register_owned_reservation("bot-1")
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fake_deliver(_bot_id: str):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return SimpleNamespace(has_owned=True)

        with patch(
            "nonebot_plugin_rollpig_plus.reservation_flow.deliver_ready_reservations",
            side_effect=fake_deliver,
        ):
            reservation_delivery.schedule_opportunistic_delivery("bot-1", force=True)
            await asyncio.wait_for(entered.wait(), timeout=2)
            reservation_delivery.schedule_opportunistic_delivery("bot-1", force=True)
            release.set()
            await asyncio.sleep(0.05)

        self.assertEqual(calls, 2)


class CloudProtocolAndAiValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_request_sends_no_json_body_and_domain_404_keeps_snapshot_enabled(self) -> None:
        captured: list[dict] = []

        async def fake_request(method: str, path: str, **kwargs):
            captured.append({"method": method, "path": path, **kwargs})
            request = httpx.Request(method, f"https://cloud.example{path}")
            return httpx.Response(200, json={"pig_id": "pig"}, request=request)

        cloud = object.__new__(CloudStore)
        cloud.base_url = "https://cloud.example"
        cloud.strict_mode = True
        cloud._daily_roll_snapshot_supported = None
        cloud._client = SimpleNamespace(request=AsyncMock(side_effect=fake_request))

        await cloud._request("GET", "/v1/daily-rolls", params={"user_id": "u1"})
        self.assertNotIn("json", captured[0])

        req = httpx.Request("PUT", "https://cloud.example/v1/daily-rolls/snapshot")
        resp = httpx.Response(404, json={"detail": "每日抽取记录不存在"}, request=req)
        err = CloudStoreError("not found")
        err.__cause__ = httpx.HTTPStatusError("not found", request=req, response=resp)
        cloud._request = AsyncMock(side_effect=err)
        snapshot = DailyRollSnapshot(
            date_str="2026-10-28",
            pig_id="pig",
            is_new_pig=True,
            previous_copies=0,
            copies_after_roll=1,
            collection_size_after_roll=1,
            resource_version="v1",
        )
        self.assertFalse(await cloud.complete_daily_roll_snapshot("u1", snapshot))
        self.assertIsNone(cloud._daily_roll_snapshot_supported)

    async def test_ai_invalid_template_not_saved_and_format_does_not_reexpand_nickname(self) -> None:
        manager = roast_manager_module.RoastManager.__new__(roast_manager_module.RoastManager)
        formatted = manager._format_text(
            "{k}把{v}烤成了{food}",
            origin="野猪",
            food="培根",
            killer="我是{v}的爹",
            victim="小明",
        )
        self.assertEqual(formatted, "我是{v}的爹把小明烤成了培根")

        manager.ai_ready = True
        manager.client = object()
        manager.library = {}
        manager._partition_texts = lambda *_args: ([], [])
        manager._call_ai = AsyncMock(return_value="只有{k}忘了受害者占位符")
        manager._save_new_text = AsyncMock()

        result = await manager.get_roast_text(
            {"id": "pig", "name": "猪"},
            {"id": "bacon", "name": "培根"},
            operator_name="甲",
            target_name="乙",
        )
        manager._save_new_text.assert_not_awaited()
        self.assertIn("甲", result)
        self.assertIn("乙", result)


class RendererTimelineAndRoastFallbackTests(unittest.IsolatedAsyncioTestCase):
    def test_catalog_font_cache_size_and_card_wrap_accuracy(self) -> None:
        self.assertGreaterEqual(catalog_pillow_renderer._load_font.cache_info().maxsize or 0, 32)
        canvas = Image.new("RGB", (800, 800), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        font = card_renderer._load_font(28)
        try:
            text = "一二三四五六七八九十 一二三四五六七八九十"
            exact_width = card_renderer._measure_text(draw, "一二三四五六七八九十", font)
            wrapped = card_renderer._wrap_text_by_width(draw, text, font, exact_width, max_lines=2)
            self.assertEqual(wrapped, ["一二三四五六七八九十", "一二三四五六七八九十"])

            long_token = "A" * 80
            broken = card_renderer._wrap_text_by_width(draw, long_token, font, exact_width, max_lines=2)
            self.assertEqual(len(broken), 2)
            for line in broken:
                self.assertLessEqual(card_renderer._measure_text(draw, line, font), exact_width)
            self.assertTrue(broken[-1].endswith("…"))
        finally:
            canvas.close()

    def test_daily_report_texture_cache_is_bounded(self) -> None:
        renderer = create_daily_report_card_renderer()
        try:
            for index in range(renderer.MAX_TEXTURE_CACHE_ENTRIES + 8):
                renderer._distress_alpha("ink-texture-black", (64 + index, 64))
            self.assertLessEqual(len(renderer._texture_cache), renderer.MAX_TEXTURE_CACHE_ENTRIES)
        finally:
            renderer.close()
        self.assertEqual(renderer._texture_cache_bytes, 0)

    def test_yesterday_card_animated_gif_tolerates_blank_frame_with_union_bbox(self) -> None:
        renderer = yesterday_card_renderer.PillowCardRenderer()
        base = Image.new("RGB", (720, 900), (255, 240, 245))
        layout = SimpleNamespace(boxes={"hero": yesterday_card_renderer.Box(0, 120, 838, 450)})
        frame_visible = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
        ImageDraw.Draw(frame_visible).rectangle((40, 40, 160, 160), fill=(255, 100, 100, 255))
        frame_blank = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
        try:
            gif_bytes = yesterday_card_renderer._encode_animated_card(
                renderer,
                base,
                layout,
                ((frame_visible, 100), (frame_blank, 100)),
                hero_name="blink.gif",
            )
            self.assertTrue(gif_bytes.startswith(b"GIF"))
        finally:
            frame_visible.close()
            frame_blank.close()
            base.close()
            renderer.clear_caches()

    async def test_catalog_coalesced_render_survives_single_waiter_cancellation(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_render(**_kwargs) -> bytes:
            started.set()
            await release.wait()
            return b"png-bytes"

        catalog_renderer._catalog_cache.clear()
        catalog_renderer._catalog_render_tasks.clear()
        snapshot = CatalogSnapshot(
            draw_state=DrawState(pig_ids=["pig"], progress={}, duplicate_streak=0),
            recent_rolls={},
        )
        with patch.object(catalog_renderer, "_render_catalog_image_uncached", side_effect=slow_render):
            waiter1 = asyncio.create_task(
                catalog_renderer.render_catalog_image(user_name="甲", snapshot=snapshot, page=1)
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            waiter2 = asyncio.create_task(
                catalog_renderer.render_catalog_image(user_name="甲", snapshot=snapshot, page=1)
            )
            await asyncio.sleep(0)
            waiter1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter1
            release.set()
            self.assertEqual(await waiter2, b"png-bytes")

    def test_timeline_revalidates_after_removing_headline_event(self) -> None:
        events = normalize_daily_events(
            [
                {
                    "event_id": "e1",
                    "type": "bot_backfire",
                    "attacker": "a",
                    "target": "bot",
                    "group_id": "100",
                    "created_at": "2026-10-28T09:00:00+08:00",
                },
                {
                    "event_id": "e2",
                    "type": "success",
                    "attacker": "a",
                    "target": "b",
                    "group_id": "100",
                    "created_at": "2026-10-28T10:00:00+08:00",
                },
                {
                    "event_id": "e3",
                    "type": "success",
                    "attacker": "a",
                    "target": "c",
                    "group_id": "100",
                    "created_at": "2026-10-28T11:00:00+08:00",
                },
            ],
            group_id="100",
        )
        headline = select_headline(events)
        self.assertIsNotNone(headline)
        self.assertEqual(headline.event.event_id, "e1")
        # 剔除头条后仅剩 2 条纯成功事件，不再满足 personal_turn，也不属于同一目标 repeat_target。
        self.assertIsNone(select_timeline(events, headline))

    async def test_roast_render_failure_falls_back_to_text_outcome(self) -> None:
        matcher = SimpleNamespace(finish=AsyncMock(), send=AsyncMock())
        event = SimpleNamespace(message_id=99)
        outcome = SimpleNamespace(
            event_type="success",
            food_name="培根",
            backfire_victim_id="",
            backfire_victim_name="",
            backfire_victim_ids=(),
            backfire_victim_names=(),
            extra_text="🔥 烤成功了！",
            plain_text="",
            render_data={"id": "bacon", "name": "培根", "description": "香脆培根", "analysis": "甲把乙烤香了"},
        )
        feed = DailyFeedResult(user_id="1", status="fed", pig_id="pig", previous_level=1, new_level=2)
        with (
            patch.object(helpers.store, "append_roast_event", new=AsyncMock(return_value=feed)),
            patch.object(helpers, "render_pig_card_image", new=AsyncMock(side_effect=RuntimeError("pillow boom"))),
        ):
            await helpers.finish_roast_outcome(
                matcher,
                event,
                outcome,
                attacker_id="1",
                attacker_name="甲",
                target_id="2",
                target_name="乙",
                group_id="100",
                daily_feed_eligible=True,
            )

        matcher.finish.assert_awaited_once()
        sent_text = str(matcher.finish.await_args.args[0])
        self.assertIn("烤成功了", sent_text)
        self.assertIn("甲把乙烤香了", sent_text)
        self.assertNotEqual(sent_text, "图片生成失败。")

    def test_ensure_food_pigs_available_raises_when_missing(self) -> None:
        with patch.object(roast_flow, "get_food_pig_ids", return_value=[]):
            with self.assertRaises(RoastFoodMissingError):
                roast_flow.ensure_food_pigs_available()


if __name__ == "__main__":
    unittest.main()
