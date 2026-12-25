from __future__ import annotations

import asyncio
import datetime as dt
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from nonebot.plugin import get_plugin
from PIL import Image, ImageDraw, ImageFont

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(driver="~none")
if get_plugin("nonebot_plugin_rollpig_plus") is None:
    if nonebot.load_plugin("nonebot_plugin_rollpig_plus") is None:
        raise RuntimeError("failed to load nonebot_plugin_rollpig_plus for tests")

from nonebot_plugin_rollpig_plus import data_manager as data_manager_module
from nonebot_plugin_rollpig_plus import roll_flow as roll_flow_module
from nonebot_plugin_rollpig_plus import yesterday_card_renderer as yesterday_card_module
from nonebot_plugin_rollpig_plus.handlers import roll as roll_handler_module
from nonebot_plugin_rollpig_plus.data_manager import PigDataManager
from nonebot_plugin_rollpig_plus.resource_manager import PigExVariant, RollPigResourceManager
from nonebot_plugin_rollpig_plus.store.cloud import CloudStore, CloudStoreError
from nonebot_plugin_rollpig_plus.store.models import (
    DailyEventQueryResult,
    DailyRollResult,
    DailyRollSnapshot,
)
from nonebot_plugin_rollpig_plus.texts import YESTERDAY_EXPERIENCE_TEXTS, YESTERDAY_SUMMARY_TEXTS
from nonebot_plugin_rollpig_plus.yesterday_recap import (
    YesterdayExperience,
    YesterdayFootprint,
    YesterdayRecap,
    YesterdaySummary,
    build_yesterday_outcome_text,
    build_yesterday_recap,
    build_yesterday_summary,
    normalize_yesterday_events,
    select_yesterday_experiences,
)


DATE = "2026-08-23"


# ================================ 独立加餐快照回归样本 ================================ #


def applied_feed(**overrides) -> dict:
    """构造独立于外观补全的已结算加餐，可覆写字段验证损坏记录隔离。"""

    return {
        "status": "fed", "user_id": "user", "pig_id": "pig",
        "previous_level": 1, "new_level": 2,
        "created_at": "2026-08-23T12:00:00+00:00", **overrides,
    }


class LocalDailyRollSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_makeup_is_atomic_persistent_and_does_not_activate_reservations(self):
        yesterday = data_manager_module.rollpig_date_str(-1)
        today = data_manager_module.rollpig_date_str()
        original = await self.manager.get_or_create_today_pig("user", "pig", date_str=today)
        self.manager.data["roast_reservations"] = {
            "pending": {"date_str": yesterday, "target_id": "user", "status": "pending"},
        }
        results = await asyncio.gather(*(
            self.manager.get_or_create_today_pig(
                "user", "pig", date_str=yesterday, group_id="100", makeup=True,
            ) for _ in range(8)
        ))
        self.assertEqual(sum(result.created for result in results), 1)
        self.assertEqual(self.manager.get_draw_state("user").copies_of("pig"), 2)
        self.assertEqual(self.manager.get_daily_roll_snapshot("user", today), original.snapshot)
        self.assertEqual(self.manager.data["roast_reservations"]["pending"]["status"], "pending")
        self.assertEqual(self.manager.get_group_rolls("100", yesterday), {})
        restored = PigDataManager().get_daily_roll_snapshot("user", yesterday)
        self.assertTrue(restored.is_makeup)
        completed = replace(restored, resource_version="builtin")
        await self.manager.complete_daily_roll_snapshot("user", completed)
        self.assertTrue(PigDataManager().get_daily_roll_snapshot("user", yesterday).is_makeup)
        with self.assertRaises(ValueError):
            await self.manager.get_or_create_today_pig("user", "other", date_str=today, makeup=True)

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.data_file = Path(self.temp_dir.name) / "pig_data.json"
        self.data_file_patch = patch.object(data_manager_module, "DATA_FILE", self.data_file)
        self.data_file_patch.start()
        self.addCleanup(self.data_file_patch.stop)
        self.manager = PigDataManager()

    async def test_created_snapshot_is_atomic_and_completion_is_first_writer_wins(self):
        result = await self.manager.get_or_create_today_pig("user", "pig", date_str=DATE)

        self.assertTrue(result.snapshot and result.snapshot.outcome_available)
        self.assertEqual(
            (
                result.snapshot.is_new_pig,
                result.snapshot.previous_copies,
                result.snapshot.copies_after_roll,
                result.snapshot.collection_size_after_roll,
            ),
            (True, 0, 1, 1),
        )
        created_at = self.manager.data["daily_roll_snapshots"][DATE]["user"].get("created_at")
        self.assertTrue(created_at)

        completed = replace(
            result.snapshot,
            resource_version="2026-08-20.1",
            resolved_variant_level=2,
            resolved_image_name="pig_ex2.png",
            unlocked_variant_levels=(2,),
            unlocked_variant_fields=frozenset({"image", "description"}),
        )
        self.assertTrue(await self.manager.complete_daily_roll_snapshot("user", completed))
        self.assertTrue(await self.manager.complete_daily_roll_snapshot("user", completed))
        self.assertEqual(
            self.manager.data["daily_roll_snapshots"][DATE]["user"].get("created_at"),
            created_at,
        )

        with self.assertRaises(ValueError):
            await self.manager.complete_daily_roll_snapshot(
                "user",
                replace(completed, resource_version="different"),
            )

        restored = PigDataManager().get_daily_roll_snapshot("user", DATE)
        self.assertEqual(restored, completed)

    async def test_existing_roll_uses_frozen_snapshot_instead_of_current_progress(self):
        created = await self.manager.get_or_create_today_pig("user", "pig", date_str=DATE)
        self.manager.data["pig_progress"]["user"]["pig"]["copies"] = 5

        existing = await self.manager.get_or_create_today_pig("user", "other", date_str=DATE)

        self.assertFalse(existing.created)
        self.assertEqual((existing.previous_copies, existing.copies), (0, 1))
        self.assertEqual(existing.snapshot, created.snapshot)

    async def test_snapshot_keeps_draw_level_and_exposes_later_daily_feed(self):
        created = await self.manager.get_or_create_today_pig("user", "pig", date_str=DATE)

        with patch.object(data_manager_module, "rollpig_date_str", return_value=DATE):
            fed = await self.manager.log_roast_event(
                "success",
                "user",
                "target",
                event_id="event-1",
                settle_daily_feed=True,
            )
        restored = self.manager.get_daily_roll_snapshot("user", DATE)

        self.assertEqual(created.snapshot.expert_level_after_roll, 0)
        self.assertEqual((fed.previous_level, fed.new_level), (0, 1))
        self.assertEqual(restored.expert_level_after_roll, 0)
        self.assertEqual(restored.daily_feed_result.new_level, 1)

    async def test_old_history_remains_readable_without_fabricated_growth(self):
        self.data_file.write_text(
            json.dumps({"history": {DATE: {"user": "pig"}}}, ensure_ascii=False),
            encoding="utf-8",
        )
        manager = PigDataManager()

        snapshot = manager.get_daily_roll_snapshot("user", DATE)

        self.assertEqual((snapshot.date_str, snapshot.pig_id), (DATE, "pig"))
        self.assertFalse(snapshot.outcome_available)

    async def test_independent_feed_survives_missing_or_broken_snapshot(self):
        self.manager.data["history"] = {DATE: {"user": "pig"}}
        self.manager.data["daily_feeds"] = {DATE: {"user": applied_feed()}}
        for raw in (None, "broken", {"pig_id": "other"}, {"pig_id": "pig"}):
            with self.subTest(raw=raw):
                self.manager.data["daily_roll_snapshots"] = {DATE: {"user": raw}}
                snapshot = self.manager.get_daily_roll_snapshot("user", DATE)
                self.assertEqual(snapshot.daily_feed_result.new_level, 2)
                self.assertFalse(snapshot.outcome_available)
                self.assertIsNone(snapshot.copies_after_roll)
                self.assertEqual(snapshot.unlocked_variant_fields, frozenset())

    async def test_invalid_independent_feed_is_ignored(self):
        self.manager.data["history"] = {DATE: {"user": "pig"}}
        for overrides in (
            {"user_id": "other"}, {"pig_id": "other"}, {"status": "already_fed"},
            {"previous_level": -1}, {"new_level": 6}, {"new_level": "bad"},
            {"new_level": True}, {"new_level": 2.5}, {"previous_level": 2},
        ):
            with self.subTest(overrides=overrides):
                self.manager.data["daily_feeds"] = {DATE: {"user": applied_feed(**overrides)}}
                snapshot = self.manager.get_daily_roll_snapshot("user", DATE)
                self.assertIsNone(snapshot.daily_feed_result)
                migrated = self.manager._migrate(self.manager.data, persist=False)
                if "pig_id" not in overrides:
                    self.assertNotIn("user", migrated["daily_feeds"].get(DATE, {}))
                # 迁移只校验记录自身；历史身份匹配由读取入口负责，不能误删独立事实。
                self.manager.data = migrated
                self.assertIsNone(self.manager.get_daily_roll_snapshot("user", DATE).daily_feed_result)

    async def test_broken_snapshot_day_is_isolated_without_losing_history(self):
        self.data_file.write_text(
            json.dumps({
                "history": {DATE: {"user": "pig"}},
                "daily_roll_snapshots": {DATE: "broken"},
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        manager = PigDataManager()
        snapshot = manager.get_daily_roll_snapshot("user", DATE)

        self.assertEqual((snapshot.date_str, snapshot.pig_id), (DATE, "pig"))
        self.assertFalse(snapshot.outcome_available)
        self.assertEqual(manager.data["daily_roll_snapshots"][DATE], {})

    async def test_event_ids_timestamps_and_user_filter_are_persisted(self):
        with patch.object(data_manager_module, "rollpig_date_str", return_value=DATE):
            await self.manager.log_roast_event(
                "success",
                "user",
                "target",
                attacker_name="用户",
                target_name="目标",
                food="烤猪",
                group_id="100",
            )
            await self.manager.log_roast_event(
                "success",
                "other",
                "target-2",
                group_id="100",
            )

        events = self.manager.get_daily_events(DATE, group_id="100", user_id="user")

        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0]["event_id"]), 32)
        self.assertIn("T", events[0]["created_at"])

    async def test_history_cleanup_removes_matching_snapshots(self):
        await self.manager.get_or_create_today_pig("user", "pig", date_str="2026-01-01")

        await self.manager.clean_old_history(days_to_keep=14)

        self.assertNotIn("2026-01-01", self.manager.data["history"])
        self.assertNotIn("2026-01-01", self.manager.data["daily_roll_snapshots"])


class CloudDailyRollSnapshotCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_cloud_makeup_does_not_fall_back_to_normal_draw(self):
        from nonebot_plugin_rollpig_plus.store.cloud import CloudMakeupUnsupportedError
        store = object.__new__(CloudStore)
        response = httpx.Response(404, request=httpx.Request("POST", "https://example.test/v1/daily-rolls/makeup"))
        cause = httpx.HTTPStatusError("missing", request=response.request, response=response)
        error = CloudStoreError("missing")
        error.__cause__ = cause
        store._request = AsyncMock(side_effect=error)
        with self.assertRaises(CloudMakeupUnsupportedError):
            await store.get_or_create_daily_roll("user", "pig", date_str=DATE, makeup=True)
        self.assertEqual(store._request.await_count, 1)
        self.assertEqual(store._request.await_args.args[1], "/v1/daily-rolls/makeup")
        snapshot = CloudStore._parse_daily_roll_snapshot(
            {"pig_id": "pig", "is_makeup": True}, date_str=DATE,
        )
        self.assertTrue(snapshot.is_makeup)

    async def test_feed_survives_all_appearance_completion_states(self):
        store = object.__new__(CloudStore)
        for outcome in (None, {"snapshot_available": False}, {"snapshot_available": True}):
            with self.subTest(outcome=outcome):
                store._request = AsyncMock(return_value={
                    "pig_id": "pig", "daily_feed_result": applied_feed(),
                    "outcome_snapshot": outcome,
                })
                snapshot = await store.get_daily_roll_snapshot("user", DATE)
                self.assertEqual(snapshot.daily_feed_result.new_level, 2)
                if not outcome or not outcome["snapshot_available"]:
                    self.assertFalse(snapshot.outcome_available)
                    self.assertIsNone(snapshot.expert_level_after_roll)
                    self.assertEqual(snapshot.unlocked_variant_levels, ())

    async def test_invalid_feed_does_not_break_cloud_snapshot(self):
        store = object.__new__(CloudStore)
        for overrides in (
            {"user_id": "other"}, {"pig_id": "other"}, {"status": "already_fed"},
            {"previous_level": -1}, {"new_level": 6}, {"new_level": "bad"},
            {"new_level": True}, {"new_level": 2.5}, {"previous_level": 2},
        ):
            with self.subTest(overrides=overrides):
                store._request = AsyncMock(return_value={
                    "pig_id": "pig", "daily_feed_result": applied_feed(**overrides),
                })
                snapshot = await store.get_daily_roll_snapshot("user", DATE)
                current = await store.get_or_create_daily_roll("user", "pig", date_str=DATE)
                self.assertIsNone(snapshot.daily_feed_result)
                self.assertIsNone(current.snapshot.daily_feed_result)

    async def test_snapshot_read_supplies_non_strict_fallback(self):
        store = object.__new__(CloudStore)
        store._request = AsyncMock(return_value={"pig_id": None})

        snapshot = await store.get_daily_roll_snapshot("user", DATE)

        self.assertIsNone(snapshot)
        store._request.assert_awaited_once_with(
            "GET",
            "/v1/daily-rolls/by-date",
            params={"user_id": "user", "date_str": DATE},
            fallback={"pig_id": None},
        )

    async def test_new_and_legacy_responses_are_distinguished(self):
        store = object.__new__(CloudStore)
        store._request = AsyncMock(return_value={
            "pig_id": "pig",
            "is_new_pig": False,
            "previous_copies": 2,
            "copies": 3,
            "outcome_snapshot": {
                "snapshot_available": True,
                "collection_size_after_roll": 37,
                "resource_version": "2026-08-20.1",
                "resolved_variant_level": 2,
                "resolved_image_name": "pig_ex2.png",
                "unlocked_variant_levels": [2],
                "unlocked_variant_fields": ["image", "analysis"],
            },
        })

        snapshot = await store.get_daily_roll_snapshot("user", DATE)

        self.assertTrue(snapshot.outcome_available)
        self.assertEqual(snapshot.unlocked_variant_fields, frozenset({"image", "analysis"}))

        store._request = AsyncMock(return_value={"pig_id": "pig", "created": False})
        legacy = await store.get_daily_roll_snapshot("user", DATE)
        self.assertFalse(legacy.outcome_available)

    async def test_pending_cloud_snapshot_is_only_exposed_to_completion_flow(self):
        payload = {
            "pig_id": "pig",
            "created": True,
            "is_new_pig": True,
            "previous_copies": 0,
            "copies": 1,
            "previous_duplicate_streak": 0,
            "duplicate_streak": 0,
            "outcome_snapshot": {
                "snapshot_available": False,
                "collection_size_after_roll": 37,
                "resource_version": "",
                "resolved_variant_level": 0,
                "resolved_image_name": "",
                "unlocked_variant_levels": [],
                "unlocked_variant_fields": [],
            },
        }
        store = object.__new__(CloudStore)
        store._request = AsyncMock(return_value=payload)

        historical = await store.get_daily_roll_snapshot("user", DATE)
        current = await store.get_or_create_daily_roll("user", "pig", date_str=DATE)

        self.assertFalse(historical.outcome_available)
        self.assertTrue(current.snapshot and current.snapshot.outcome_available)
        self.assertEqual(current.snapshot.collection_size_after_roll, 37)
        self.assertEqual(current.snapshot.resource_version, "")
        self.assertIsNone(current.snapshot.resolved_variant_level)

    async def test_old_cloud_snapshot_endpoint_is_disabled_after_first_404(self):
        request = httpx.Request("PUT", "https://cloud.example/v1/daily-rolls/snapshot")
        response = httpx.Response(404, request=request)
        status_error = httpx.HTTPStatusError("not found", request=request, response=response)
        cloud_error = CloudStoreError("not found")
        cloud_error.__cause__ = status_error

        store = object.__new__(CloudStore)
        store._daily_roll_snapshot_supported = None
        store._request = AsyncMock(side_effect=cloud_error)
        snapshot = DailyRollSnapshot(
            date_str=DATE,
            pig_id="pig",
            is_new_pig=True,
            previous_copies=0,
            copies_after_roll=1,
            collection_size_after_roll=1,
            resource_version="version",
        )

        self.assertFalse(await store.complete_daily_roll_snapshot("user", snapshot))
        self.assertFalse(await store.complete_daily_roll_snapshot("user", snapshot))
        self.assertEqual(store._request.await_count, 1)

    async def test_event_query_failure_is_not_reported_as_zero_events(self):
        store = object.__new__(CloudStore)
        store._request = AsyncMock(side_effect=CloudStoreError("offline"))

        result = await store.query_daily_events(DATE, user_id="user")

        self.assertFalse(result.available)
        self.assertEqual(result.items, ())

    async def test_daily_report_event_read_preserves_cloud_failure(self):
        store = object.__new__(CloudStore)
        store._request = AsyncMock(side_effect=CloudStoreError("offline"))

        with self.assertRaises(CloudStoreError):
            await store.list_daily_events(DATE, group_id="group")


class DailyRollAppearanceSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        with Image.new("RGBA", (8, 8), (255, 180, 200, 255)) as image:
            image.save(self.root / "pig.png", format="PNG")
        with Image.new("RGBA", (8, 8), (120, 180, 255, 255)) as image:
            image.save(self.root / "pig_ex2.png", format="PNG")
        self.manager = RollPigResourceManager()
        self.manager.pig_list = [{"id": "pig", "name": "猪", "description": "基础", "analysis": "基础"}]
        self.manager.pig_map = {"pig": self.manager.pig_list[0]}
        self.manager.image_dirs = [self.root]
        self.manager.resource_version = "test-version"

    def _result(self) -> DailyRollResult:
        snapshot = DailyRollSnapshot(
            date_str=DATE,
            pig_id="pig",
            is_new_pig=False,
            previous_copies=2,
            copies_after_roll=3,
            collection_size_after_roll=20,
        )
        return DailyRollResult("pig", True, previous_copies=2, copies=3, snapshot=snapshot)

    def test_precise_variant_fields_are_saved(self):
        self.manager.ex_variants = {
            "pig": {
                2: PigExVariant(
                    pig_id="pig",
                    level=2,
                    image_path=self.root / "pig_ex2.png",
                    description="新描述",
                )
            }
        }
        with patch.object(roll_flow_module, "pig_resource_manager", self.manager):
            snapshot = roll_flow_module.build_completed_daily_roll_snapshot(
                self._result(),
                self.manager.pig_map["pig"],
            )

        self.assertEqual(snapshot.resolved_image_name, "pig_ex2.png")
        self.assertEqual(snapshot.unlocked_variant_levels, (2,))
        self.assertEqual(snapshot.unlocked_variant_fields, frozenset({"image", "description"}))

    def test_missing_variant_image_does_not_claim_unlock(self):
        self.manager.ex_variants = {
            "pig": {
                2: PigExVariant(
                    pig_id="pig",
                    level=2,
                    image_path=self.root / "missing.png",
                    description="不会单独应用",
                )
            }
        }
        with patch.object(roll_flow_module, "pig_resource_manager", self.manager):
            snapshot = roll_flow_module.build_completed_daily_roll_snapshot(
                self._result(),
                self.manager.pig_map["pig"],
            )

        self.assertEqual(snapshot.resolved_image_name, "pig.png")
        self.assertEqual(snapshot.unlocked_variant_levels, ())
        self.assertEqual(snapshot.unlocked_variant_fields, frozenset())

    def test_broken_variant_image_does_not_claim_unlock(self):
        broken = self.root / "pig_ex2_broken.png"
        broken.write_bytes(b"this is not a png")
        self.manager.ex_variants = {
            "pig": {
                2: PigExVariant(
                    pig_id="pig",
                    level=2,
                    image_path=broken,
                    analysis="不会随坏图应用",
                )
            }
        }
        with patch.object(roll_flow_module, "pig_resource_manager", self.manager):
            snapshot = roll_flow_module.build_completed_daily_roll_snapshot(
                self._result(),
                self.manager.pig_map["pig"],
            )

        self.assertEqual(snapshot.resolved_image_name, "pig.png")
        self.assertEqual(snapshot.resolved_variant_level, 0)
        self.assertEqual(snapshot.unlocked_variant_fields, frozenset())

    def test_decompression_bomb_variant_image_does_not_claim_unlock(self):
        self.manager.ex_variants = {
            "pig": {
                2: PigExVariant(
                    pig_id="pig",
                    level=2,
                    image_path=self.root / "pig_ex2.png",
                    analysis="不会随异常图片应用",
                )
            }
        }
        with (
            patch.object(Image, "MAX_IMAGE_PIXELS", 20),
            patch.object(roll_flow_module, "pig_resource_manager", self.manager),
        ):
            snapshot = roll_flow_module.build_completed_daily_roll_snapshot(
                self._result(),
                self.manager.pig_map["pig"],
            )

        self.assertEqual(snapshot.resolved_image_name, "pig.png")
        self.assertEqual(snapshot.resolved_variant_level, 0)
        self.assertEqual(snapshot.unlocked_variant_fields, frozenset())


class DailyRollSnapshotCompletionIsolationTests(unittest.IsolatedAsyncioTestCase):
    def _result(self, *, resource_version: str = "") -> DailyRollResult:
        return DailyRollResult(
            "pig",
            True,
            previous_copies=0,
            copies=1,
            snapshot=DailyRollSnapshot(
                date_str=DATE,
                pig_id="pig",
                is_new_pig=True,
                previous_copies=0,
                copies_after_roll=1,
                collection_size_after_roll=1,
                resource_version=resource_version,
            ),
        )

    async def test_resource_resolution_failure_does_not_block_daily_roll(self):
        result = self._result()
        with patch.object(
            roll_flow_module,
            "build_completed_daily_roll_snapshot",
            side_effect=RuntimeError("broken resources"),
        ), patch.object(roll_flow_module.store, "complete_daily_roll_snapshot", new=AsyncMock()) as complete:
            resolved = await roll_flow_module._complete_daily_roll_snapshot("user", result, {"id": "pig"})

        self.assertIs(resolved, result)
        complete.assert_not_awaited()

    async def test_completed_snapshot_is_not_redecoded_or_resubmitted(self):
        result = self._result(resource_version="2026-08-20.1")
        with patch.object(
            roll_flow_module,
            "build_completed_daily_roll_snapshot",
        ) as build, patch.object(
            roll_flow_module.store,
            "complete_daily_roll_snapshot",
            new=AsyncMock(),
        ) as complete:
            resolved = await roll_flow_module._complete_daily_roll_snapshot("user", result, {"id": "pig"})

        self.assertIs(resolved, result)
        build.assert_not_called()
        complete.assert_not_awaited()

    async def test_cloud_winner_missing_locally_does_not_use_proposed_pig(self):
        proposed_pig = {"id": "pig-a", "name": "本机候选猪"}
        cloud_result = DailyRollResult(
            pig_id="pig-b",
            created=False,
            is_new_pig=True,
            copies=1,
            snapshot=DailyRollSnapshot(
                date_str=DATE,
                pig_id="pig-b",
                is_new_pig=True,
                previous_copies=0,
                copies_after_roll=1,
                collection_size_after_roll=1,
            ),
        )
        fake_store = SimpleNamespace(
            get_daily_roll=AsyncMock(return_value=None),
            get_or_create_daily_roll=AsyncMock(return_value=cloud_result),
        )
        fake_manager = SimpleNamespace(
            pig_list=[proposed_pig],
            pig_map={"pig-a": proposed_pig},
        )

        with (
            patch.object(roll_flow_module, "store", fake_store),
            patch.object(roll_flow_module, "pig_resource_manager", fake_manager),
            patch.object(
                roll_flow_module,
                "pick_daily_roll_candidate",
                new=AsyncMock(return_value=proposed_pig),
            ),
            patch.object(
                roll_flow_module,
                "_complete_daily_roll_snapshot",
                new=AsyncMock(),
            ) as complete,
        ):
            resolution = await roll_flow_module.resolve_daily_pig(
                "user",
                "group",
                include_progress=True,
            )

        self.assertIsNone(resolution.pig)
        self.assertTrue(resolution.missing_resources)
        self.assertTrue(resolution.recorded_pig_missing)
        self.assertEqual(resolution.growth_text, "")
        self.assertIsNone(resolution.ex_level)
        complete.assert_not_awaited()

    async def test_existing_roll_missing_locally_uses_recorded_pig_warning(self):
        fake_store = SimpleNamespace(
            get_daily_roll=AsyncMock(return_value="pig-b"),
        )
        fake_manager = SimpleNamespace(pig_map={})

        with (
            patch.object(roll_flow_module, "store", fake_store),
            patch.object(roll_flow_module, "pig_resource_manager", fake_manager),
        ):
            resolution = await roll_flow_module.resolve_daily_pig("user", "group")

        self.assertIsNone(resolution.pig)
        self.assertTrue(resolution.missing_resources)
        self.assertTrue(resolution.recorded_pig_missing)
        self.assertEqual(
            roll_flow_module.RECORDED_PIG_RESOURCE_MISSING_TEXT,
            "你的今日小猪已经抽出来了，但当前 Bot 的小猪资源暂时缺失，请稍后再试。",
        )


class YesterdayRecapBusinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_makeup_card_does_not_read_historical_events_or_protection(self):
        self.snapshot = replace(self.snapshot, is_makeup=True)
        self.resources.pig_map["pig"].update(description="今天也在写代码", analysis="键盘旁住着一只小猪。")
        recap_store = self._store([self._event(1)], protected=True)
        recap = await build_yesterday_recap(
            "user", date_str=DATE, group_id="100", recap_store=recap_store,
            resources=self.resources,
        )
        self.assertTrue(recap.roll.is_makeup)
        self.assertEqual(recap.pig_description, "今天也在写代码")
        self.assertEqual(recap.pig_analysis, "键盘旁住着一只小猪。")
        self.assertEqual(recap.outcome_text, build_yesterday_outcome_text(self.snapshot))
        data = yesterday_card_module.build_yesterday_card_data(recap, hero_path=None)
        self.assertEqual(data.title, "昨日小猪 · 补签")
        self.assertEqual(data.role_prefix, "补签抽到 ")
        self.assertEqual(len(data.sections), 1)
        self.assertEqual(data.sections[0].title, recap.pig_description)
        self.assertEqual(data.sections[0].body[0].text, recap.pig_analysis)
        self.assertEqual(recap.experiences, ())
        self.assertEqual(recap.aftereffect_text, "")
        recap_store.query_daily_events.assert_not_awaited()
        recap_store.get_protection_base_level.assert_not_awaited()

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        (self.root / "pig.png").write_bytes(b"base")
        self.resources = RollPigResourceManager()
        self.resources.pig_list = [{"id": "pig", "name": "猪序员"}]
        self.resources.pig_map = {"pig": self.resources.pig_list[0]}
        self.resources.image_dirs = [self.root]
        self.snapshot = DailyRollSnapshot(
            date_str=DATE,
            pig_id="pig",
            is_new_pig=False,
            previous_copies=2,
            copies_after_roll=3,
            collection_size_after_roll=37,
            resource_version="2026-08-20.1",
            resolved_variant_level=2,
            resolved_image_name="pig_ex2.png",
            unlocked_variant_levels=(2,),
            unlocked_variant_fields=frozenset({"image", "description"}),
        )

    def _event(self, index: int, event_type: str = "success", **overrides) -> dict:
        payload = {
            "event_id": str(index),
            "created_at": f"2026-08-23T0{index}:00:00+00:00",
            "type": event_type,
            "attacker": "user",
            "target": f"target-{index}",
            "attacker_name": "本人",
            "target_name": f"目标{index}",
            "food": "烤乳猪",
            "group_id": "100",
        }
        payload.update(overrides)
        return payload

    def _store(
        self,
        events: list[dict],
        *,
        available: bool = True,
        protected: bool = False,
        daily_level: int | None = None,
    ):
        """protected 表示持有日报保护；daily_level 可单独模拟其他来源的保护。"""
        return SimpleNamespace(
            get_daily_roll_snapshot=AsyncMock(return_value=self.snapshot),
            query_daily_events=AsyncMock(return_value=DailyEventQueryResult(tuple(events), available)),
            get_protection_base_level=AsyncMock(
                return_value=daily_level if daily_level is not None else (3 if protected else 0)
            ),
        )

    def test_outcome_uses_one_combined_slot(self):
        self.assertEqual(
            build_yesterday_outcome_text(self.snapshot),
            "EX Lv.1 → 2 · 新立绘与介绍已解锁",
        )
        new_pig = replace(
            self.snapshot,
            is_new_pig=True,
            previous_copies=0,
            copies_after_roll=1,
            collection_size_after_roll=37,
            unlocked_variant_fields=frozenset(),
        )
        self.assertEqual(build_yesterday_outcome_text(new_pig), "新猪入圈 · 图鉴第 37 只")
        self.assertEqual(build_yesterday_outcome_text(DailyRollSnapshot(DATE, "pig")), "")

    async def test_zero_events_has_fact_only_and_missing_variant_falls_back(self):
        recap = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=self._store([]),
            resources=self.resources,
        )

        self.assertEqual(recap.image_path, self.root / "pig.png")
        self.assertEqual(recap.fallback_image_path, self.root / "pig.png")
        self.assertEqual(recap.summary.text, "本群昨天没有发生与你有关的烤猪事件。")
        self.assertEqual((recap.footprints, recap.experiences), ((), ()))

    async def test_replay_uses_current_name_and_newly_published_ex_image(self):
        new_variant = self.root / "pig_ex2_new.png"
        new_variant.write_bytes(b"new ex2")
        self.snapshot = replace(
            self.snapshot,
            resolved_image_name="pig.png",
            resolved_variant_level=0,
            unlocked_variant_levels=(),
            unlocked_variant_fields=frozenset(),
        )
        self.resources.pig_map["pig"]["name"] = "新版猪序员"
        self.resources.ex_variants = {
            "pig": {
                2: PigExVariant(
                    pig_id="pig",
                    level=2,
                    image_path=new_variant,
                )
            }
        }

        recap = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=self._store([]),
            resources=self.resources,
        )

        self.assertEqual(recap.pig_name, "新版猪序员")
        self.assertEqual(recap.image_path, new_variant)
        self.assertEqual(recap.fallback_image_path, self.root / "pig.png")
        self.assertEqual(recap.outcome_text, "EX Lv.1 → 2")

    async def test_removed_pig_keeps_facts_and_uses_image_free_card(self):
        self.resources.pig_list = []
        self.resources.pig_map = {}

        recap = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=self._store([]),
            resources=self.resources,
        )

        self.assertEqual(recap.pig_name, "pig")
        self.assertIsNone(recap.image_path)
        self.assertIsNone(recap.fallback_image_path)
        self.assertEqual(recap.outcome_text, "EX Lv.1 → 2 · 新立绘与介绍已解锁")
        self.assertEqual(recap.summary.text, "本群昨天没有发生与你有关的烤猪事件。")

    async def test_pending_snapshot_uses_feed_appearance_without_inventing_draw_outcome(self):
        variant = self.root / "pig_ex2.png"
        variant.write_bytes(b"ex2")
        self.resources.ex_variants = {
            "pig": {2: PigExVariant(pig_id="pig", level=2, image_path=variant)},
        }
        self.snapshot = CloudStore._parse_daily_roll_snapshot(
            {"pig_id": "pig", "daily_feed_result": applied_feed(),
             "outcome_snapshot": {"snapshot_available": False}},
            date_str=DATE, user_id="user",
        )
        recap = await build_yesterday_recap(
            "user", group_id="100", date_str=DATE,
            recap_store=self._store([]), resources=self.resources,
        )
        self.assertEqual(recap.image_path, variant)
        self.assertEqual(recap.outcome_text, "")

    async def test_multi_events_select_two_families_and_stable_summary(self):
        events = [self._event(index) for index in range(1, 5)]
        events.append(self._event(
            5,
            "escape",
            attacker="other",
            target="user",
            attacker_name="追猪人",
            target_name="本人",
        ))
        store = self._store(events)

        first = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=store,
            resources=self.resources,
        )
        second = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=store,
            resources=self.resources,
        )

        self.assertEqual(first, second)
        self.assertEqual([item.family for item in first.experiences], ["escape_as_target", "success_as_attacker"])
        self.assertEqual(first.summary.kind, "chef")
        self.assertEqual([(item.kind, item.count) for item in first.footprints], [
            ("escaped_count", 1),
            ("success_count", 4),
        ])

    async def test_private_scope_anonymizes_external_names(self):
        events = [self._event(
            1,
            "success",
            attacker="Alice-id",
            target="user",
            attacker_name="Alice",
            target_name="本人",
            group_id="987654",
        )]
        store = self._store(events)

        recap = await build_yesterday_recap(
            "user",
            date_str=DATE,
            recap_store=store,
            resources=self.resources,
        )

        output = " ".join(item.text for item in recap.experiences)
        self.assertNotIn("Alice", output)
        self.assertNotIn("987654", output)
        self.assertEqual(recap.scope, "cross_group")
        store.query_daily_events.assert_awaited_with(date_str=DATE, group_id=None, user_id="user")

    async def test_reservation_backfire_uses_real_victim_instead_of_owner(self):
        raw = self._event(
            1,
            "backfire",
            attacker="owner",
            target="target",
            reservation_id="reservation",
            participant_ids=["owner", "user"],
            participant_names=["主厨", "本人"],
            participant_count=2,
            backfire_victim_id="user",
            backfire_victim_name="本人",
        )
        normalized = normalize_yesterday_events([raw], date_str=DATE, user_id="user")

        self.assertEqual((normalized[0].family, normalized[0].user_role), (
            "reservation_backfire_victim",
            "backfire_victim",
        ))

        owner_view = normalize_yesterday_events([raw], date_str=DATE, user_id="owner")
        self.assertEqual(owner_view[0].family, "reservation_backfire_participant")

    def test_reservation_count_pools_include_owner_and_keep_unknown_fallback(self):
        single = normalize_yesterday_events(
            [self._event(
                1,
                "success",
                reservation_id="single",
                participant_ids=[],
                participant_count=0,
            )],
            date_str=DATE,
            user_id="user",
        )[0]
        self.assertEqual((single.family, single.participant_ids, single.participant_count), (
            "reservation_success_participant",
            ("user",),
            1,
        ))
        single_text = select_yesterday_experiences(
            (single,),
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        )[0].text
        self.assertIn(single_text, {
            template.format(target="目标1", food="烤乳猪")
            for template in YESTERDAY_EXPERIENCE_TEXTS["reservation_success_participant_single"]
        })

        multi = normalize_yesterday_events(
            [self._event(
                2,
                "success",
                reservation_id="multi",
                participant_ids=["user", "helper"],
                participant_names=["本人", "帮厨"],
                participant_count=2,
            )],
            date_str=DATE,
            user_id="user",
        )[0]
        multi_text = select_yesterday_experiences(
            (multi,),
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        )[0].text
        self.assertEqual(multi.participant_count, 2)
        self.assertIn(multi_text, {
            template.format(target="目标2", food="烤乳猪", participant_count=2)
            for template in YESTERDAY_EXPERIENCE_TEXTS["reservation_success_participant_multi"]
        })

        unknown = normalize_yesterday_events(
            [self._event(
                3,
                "success",
                attacker="",
                target="user",
                target_name="本人",
                reservation_id="unknown",
                participant_ids=[],
                participant_count=0,
            )],
            date_str=DATE,
            user_id="user",
        )[0]
        unknown_text = select_yesterday_experiences(
            (unknown,),
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        )[0].text
        self.assertEqual(unknown.participant_count, 0)
        self.assertIn(unknown_text, {
            template.format(food="烤乳猪")
            for template in YESTERDAY_EXPERIENCE_TEXTS["reservation_success_target_unknown"]
        })

    def test_special_target_uses_role_and_state_specific_pool(self):
        for index, reason in enumerate(("human", "food", "eaten", "sold"), start=1):
            raw = self._event(
                index,
                "reserved_special",
                attacker="owner",
                target="user",
                attacker_name="主厨",
                target_name="本人",
                reservation_id=f"special-{reason}",
                participant_ids=["owner"],
                participant_names=["主厨"],
                special_reason=reason,
            )
            target_view = normalize_yesterday_events([raw], date_str=DATE, user_id="user")
            owner_view = normalize_yesterday_events([raw], date_str=DATE, user_id="owner")

            self.assertEqual(target_view[0].family, f"reserved_special_target_{reason}")
            self.assertEqual(owner_view[0].family, "reserved_special_participant")

        missing_reason = self._event(
            5,
            "reserved_special",
            attacker="owner",
            target="user",
            reservation_id="legacy-special",
            participant_ids=["owner"],
        )
        self.assertEqual(normalize_yesterday_events(
            [missing_reason],
            date_str=DATE,
            user_id="user",
        ), ())

    def test_summary_uses_fixed_conflict_priority(self):
        chef_and_chaotic = [self._event(index) for index in range(1, 5)]
        chef_and_chaotic.extend(
            self._event(
                index,
                "success",
                attacker=f"other-{index}",
                target="user",
                attacker_name=f"群友{index}",
                target_name="本人",
            )
            for index in range(5, 7)
        )
        events = normalize_yesterday_events(chef_and_chaotic, date_str=DATE, user_id="user")
        self.assertEqual(build_yesterday_summary(
            events,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        ).kind, "chef")

        team_and_chef = normalize_yesterday_events(
            [
                self._event(
                    index,
                    "success",
                    reservation_id=f"reservation-{index}",
                    participant_ids=["user", f"helper-{index}"],
                    participant_count=2,
                )
                for index in range(1, 4)
            ],
            date_str=DATE,
            user_id="user",
        )
        self.assertEqual(build_yesterday_summary(
            team_and_chef,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        ).kind, "team_player")

        solo_reservations = normalize_yesterday_events(
            [
                self._event(
                    index,
                    "success",
                    reservation_id=f"solo-reservation-{index}",
                    participant_ids=["user"],
                    participant_count=1,
                )
                for index in range(1, 4)
            ],
            date_str=DATE,
            user_id="user",
        )
        self.assertEqual(build_yesterday_summary(
            solo_reservations,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        ).kind, "chef")

        self_and_cursed = normalize_yesterday_events(
            [
                self._event(1, "self_roast", target="user"),
                self._event(2, "self_roast", target="user"),
                self._event(3, "backfire"),
                self._event(4, "backfire"),
            ],
            date_str=DATE,
            user_id="user",
        )
        self.assertEqual(build_yesterday_summary(
            self_and_cursed,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        ).kind, "self_service")

    async def test_event_query_failure_hides_zero_event_conclusion(self):
        recap = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=self._store([], available=False),
            resources=self.resources,
        )

        self.assertFalse(recap.events_available)
        self.assertIsNone(recap.summary)
        self.assertEqual((recap.footprints, recap.experiences), ((), ()))

    async def test_protection_becomes_today_aftereffect_only_in_group(self):
        group_recap = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=self._store([], protected=True),
            resources=self.resources,
        )
        private_store = self._store([], protected=True)
        private_recap = await build_yesterday_recap(
            "user",
            date_str=DATE,
            recap_store=private_store,
            resources=self.resources,
        )

        self.assertEqual(
            group_recap.aftereffect_text,
            "昨天挨的烤没白挨：今天你在本群获得了一层保护，普通烤猪会被拦下。",
        )
        self.assertEqual(private_recap.aftereffect_text, "")
        private_store.get_protection_base_level.assert_not_awaited()

    async def test_non_daily_protection_is_not_yesterday_aftereffect(self):
        # 手动发放或小猪自带的保护没有日报来源等级，不能说成昨天挨烤换来的。
        recap_store = self._store([], daily_level=0)
        recap = await build_yesterday_recap(
            "user",
            group_id="100",
            date_str=DATE,
            recap_store=recap_store,
            resources=self.resources,
        )

        self.assertEqual(recap.aftereffect_text, "")
        recap_store.get_protection_base_level.assert_awaited_once()
        self.assertTrue(recap_store.get_protection_base_level.await_args.kwargs["daily_only"])


class YesterdayTextPoolTests(unittest.TestCase):
    def test_pool_sizes_placeholders_and_lengths(self):
        expected_experience_keys = {
            "success_as_attacker",
            "success_as_target",
            "escape_as_target",
            "escape_as_attacker",
            "normal_backfire",
            "bot_backfire",
            "self_roast",
            "reservation_success_participant_multi",
            "reservation_success_participant_single",
            "reservation_success_participant_unknown",
            "reservation_success_target_multi",
            "reservation_success_target_single",
            "reservation_success_target_unknown",
            "reservation_escape_participant_multi",
            "reservation_escape_participant_single",
            "reservation_escape_participant_unknown",
            "reservation_escape_target_multi",
            "reservation_escape_target_single",
            "reservation_escape_target_unknown",
            "reservation_backfire_victim",
            "reservation_backfire_participant",
            "reserved_special_participant",
            "reserved_special_target_human",
            "reserved_special_target_food",
            "reserved_special_target_eaten",
            "reserved_special_target_sold",
        }
        context = {
            "attacker": "群友",
            "target": "目标",
            "victim": "倒霉蛋",
            "food": "烤乳猪",
            "participant_count": 12,
            "other_count": 11,
            "special_reason": "它以人类形态出现",
        }
        self.assertEqual(set(YESTERDAY_EXPERIENCE_TEXTS), expected_experience_keys)
        self.assertEqual(sum(map(len, YESTERDAY_EXPERIENCE_TEXTS.values())), 124)
        for family, pool in YESTERDAY_EXPERIENCE_TEXTS.items():
            self.assertTrue(pool, family)
            for template in pool:
                rendered = template.format(**context)
                self.assertNotIn("{", rendered)
                self.assertLessEqual(len(rendered), 60, (family, rendered))
        self.assertEqual(sum(map(len, YESTERDAY_SUMMARY_TEXTS.values())), 56)
        for kind, pool in YESTERDAY_SUMMARY_TEXTS.items():
            self.assertTrue(pool, kind)
            self.assertTrue(all(len(text) <= 36 for text in pool), kind)

    def test_same_signature_keeps_experience_and_summary_stable(self):
        events = normalize_yesterday_events(
            [
                {
                    "type": "success",
                    "attacker": "user",
                    "target": f"target-{index}",
                    "food": "烤乳猪",
                    "event_id": str(index),
                    "created_at": f"2026-08-23T0{index}:00:00+00:00",
                }
                for index in range(1, 4)
            ],
            date_str=DATE,
            user_id="user",
        )
        first_experiences = select_yesterday_experiences(
            events,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        )
        second_experiences = select_yesterday_experiences(
            events,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        )
        first_summary = build_yesterday_summary(
            events,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        )
        second_summary = build_yesterday_summary(
            events,
            date_str=DATE,
            user_id="user",
            scope="group",
            group_id="100",
        )

        self.assertEqual(first_experiences, second_experiences)
        self.assertEqual(first_summary, second_summary)


class YesterdayCardRendererTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_yesterday_is_made_up_then_sent_as_one_card(self):
        recap = self._recap(None)
        recap = replace(recap, roll=replace(recap.roll, is_makeup=True))
        event = SimpleNamespace(user_id="user", message_id=123, group_id=100)
        rendered = SimpleNamespace(
            data=b"card", renderer="pillow", image_format="png", width=720,
            height=900, used_fallback_image=True,
        )
        with (
            patch.object(roll_handler_module, "build_yesterday_recap", new=AsyncMock(side_effect=[None, recap])),
            patch.object(roll_handler_module, "ensure_yesterday_pig", new=AsyncMock(return_value=True)) as makeup,
            patch.object(roll_handler_module, "get_event_group_id", return_value="100"),
            patch.object(roll_handler_module, "render_yesterday_recap_card", new=AsyncMock(return_value=rendered)),
            patch.object(roll_handler_module.cmd_yest, "finish", new=AsyncMock()) as finish,
        ):
            await roll_handler_module._handle_yesterday_pig(event)
        makeup.assert_awaited_once_with("user", roll_handler_module.rollpig_date_str(-1))
        self.assertEqual(finish.await_count, 1)
        self.assertEqual([segment.type for segment in finish.await_args.args[0]], ["reply", "text", "image"])
        self.assertIn(finish.await_args.args[0][1].data["text"], roll_handler_module.YESTERDAY_MAKEUP_TEXTS)

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.cache_dir = self.root / "cache"
        self.cache_dir_patch = patch.object(
            yesterday_card_module,
            "YESTERDAY_CARD_CACHE_DIR",
            self.cache_dir,
        )
        self.cache_dir_patch.start()
        self.addCleanup(self.cache_dir_patch.stop)
        yesterday_card_module.clear_yesterday_card_renderer_caches()

    async def asyncTearDown(self) -> None:
        await yesterday_card_module.shutdown_yesterday_card_renderer()

    @staticmethod
    def _snapshot(image_name: str = "pig.png") -> DailyRollSnapshot:
        return DailyRollSnapshot(
            date_str=DATE,
            pig_id="pig",
            is_new_pig=False,
            previous_copies=1,
            copies_after_roll=2,
            collection_size_after_roll=37,
            resource_version="2026-08-20.1",
            resolved_variant_level=2,
            resolved_image_name=image_name,
            unlocked_variant_levels=(2,),
            unlocked_variant_fields=frozenset({"image", "description"}),
        )

    def _recap(
        self,
        image_path: Path | None,
        *,
        fallback_image_path: Path | None = None,
        image_name: str = "pig.png",
    ) -> YesterdayRecap:
        return YesterdayRecap(
            date_str=DATE,
            scope="group",
            group_id="100",
            roll=self._snapshot(image_name),
            pig_name="猪序员",
            image_path=image_path,
            fallback_image_path=fallback_image_path or image_path,
            resource_version="2026-08-20.1",
            outcome_text="EX Lv.1 → 2 · 新立绘与介绍已解锁",
            footprints=(
                YesterdayFootprint("success_count", "烤成别人", 4),
                YesterdayFootprint("escaped_count", "成功逃脱", 2),
                YesterdayFootprint("reservation_result_count", "已结算预约", 3),
            ),
            experiences=(
                YesterdayExperience(
                    "reservation_success_participant",
                    "你和【小明】联手，把【倒霉蛋】送进了烤箱。",
                    "event-1",
                ),
                YesterdayExperience(
                    "escape_as_target",
                    "【老王】刚伸出夹子，你已经从烤架边溜走了。",
                    "event-2",
                ),
            ),
            summary=YesterdaySummary(
                "chef",
                "昨天基本住在后厨，路过的群友都得防着你。",
            ),
            aftereffect_text=(
                "昨天挨的烤没白挨：今天你在本群获得了一层保护，普通烤猪会被拦下。"
            ),
            events_available=True,
        )

    @staticmethod
    def _hero_center(data: yesterday_card_module.CardData) -> tuple[int, int]:
        layout = yesterday_card_module._YESTERDAY_CARD_RENDERER.build_layout(
            data,
            width=yesterday_card_module.YESTERDAY_CARD_WIDTH,
            supersample=yesterday_card_module.YESTERDAY_CARD_SUPERSAMPLE,
        )
        hero_box = layout.boxes["hero"]
        scale = yesterday_card_module.YESTERDAY_CARD_WIDTH / yesterday_card_module.BASE_WIDTH
        return (
            round((hero_box.x + 109 + 310) * scale),
            round((hero_box.y + 225) * scale),
        )

    def test_card_data_maps_dynamic_sections_and_explicit_line_breaks(self) -> None:
        recap = self._recap(None)
        data = yesterday_card_module.build_yesterday_card_data(recap, hero_path=None)

        self.assertEqual(data.date, "8月23日")
        self.assertEqual(data.role, "【猪序员】")
        self.assertEqual(data.outcome_text, recap.outcome_text)
        self.assertEqual([item.icon for item in data.stats], ["flame", "runner", "flame"])
        self.assertEqual(
            [section.title for section in data.sections],
            ["昨日高光", "昨日小结", "今日余波"],
        )
        self.assertEqual(
            [section.kind for section in data.sections],
            ["highlight", "summary", "aftereffect"],
        )
        highlight = "".join(span.text for span in data.sections[0].body)
        self.assertIn("\n", highlight)
        self.assertIn("【小明】", highlight)

    def test_emoji_nickname_keeps_zwj_cluster_and_uses_noto_image(self) -> None:
        renderer = yesterday_card_module._YESTERDAY_CARD_RENDERER
        family_emoji = "👨‍👩‍👧‍👦"
        tokens = renderer._span_tokens(
            (yesterday_card_module.TextSpan(f"A{family_emoji}B", yesterday_card_module.BODY_INK),),
            28,
        )
        self.assertEqual([token.text for token in tokens], ["A", family_emoji, "B"])

        canvas = Image.new("RGBA", (240, 100), (255, 255, 255, 255))
        try:
            renderer._draw_text(
                canvas,
                ImageDraw.Draw(canvas),
                (yesterday_card_module.TextSpan("大🐷", yesterday_card_module.BODY_INK),),
                "body",
                40,
                yesterday_card_module.Box(10, 10, 200, 60),
                60,
                1,
            )
            ink_ys = [
                y
                for y in range(canvas.height)
                for x in range(10, 52)
                if (px := canvas.getpixel((x, y)))[0] < 140 and px[1] < 140 and px[2] < 140
            ]
            pink_ys = [
                y
                for y in range(canvas.height)
                for x in range(45, 110)
                if (px := canvas.getpixel((x, y)))[0] > 240 and 80 < px[1] < 230 and 80 < px[2] < 220 and px[3] > 200
            ]
            self.assertTrue(ink_ys)
            self.assertTrue(pink_ys)
            ink_center = (min(ink_ys) + max(ink_ys)) / 2.0
            emoji_center = (min(pink_ys) + max(pink_ys)) / 2.0
            self.assertLessEqual(abs(emoji_center - ink_center), 4.0)
        finally:
            canvas.close()

    def test_yesterday_title_and_body_fonts_can_be_replaced_independently(self) -> None:
        source_han = yesterday_card_module.YESTERDAY_CARD_DEFAULT_BODY_FONT
        zcool = yesterday_card_module.YESTERDAY_CARD_DEFAULT_TITLE_FONT
        renderer = yesterday_card_module.PillowCardRenderer(
            yesterday_card_module.YESTERDAY_CARD_RESOURCE_DIR,
            display_font_path=source_han,
            body_font_path=zcool,
        )

        self.assertEqual(renderer._font_paths["display"], source_han)
        self.assertEqual(renderer._font_paths["body"], zcool)
        self.assertNotEqual(
            renderer._font("display", 24, 1).getname(),
            renderer._font("body", 24, 1).getname(),
        )

    def test_bad_custom_body_font_falls_back_to_source_han(self) -> None:
        bad_font = self.root / "bad-font.ttf"
        bad_font.write_bytes(b"this is not a font")
        renderer = yesterday_card_module.PillowCardRenderer(
            yesterday_card_module.YESTERDAY_CARD_RESOURCE_DIR,
            body_font_path=bad_font,
        )

        rendered_font = renderer._font("body", 24, 1)

        self.assertEqual(
            renderer._font_paths["body"],
            yesterday_card_module.YESTERDAY_CARD_DEFAULT_BODY_FONT,
        )
        self.assertEqual(
            rendered_font.getname(),
            ImageFont.truetype(
                str(yesterday_card_module.YESTERDAY_CARD_DEFAULT_BODY_FONT),
                24,
            ).getname(),
        )

    async def test_static_card_uses_real_hero(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)

        result = await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual((result.image_format, result.used_fallback_image), ("png", False))
        data = yesterday_card_module.build_yesterday_card_data(recap, hero_path=hero.resolve())
        center = self._hero_center(data)
        with Image.open(BytesIO(result.data)) as rendered:
            self.assertEqual(rendered.format, "PNG")
            red, green, blue = rendered.convert("RGB").getpixel(center)
        self.assertGreater(green, red + 80)
        self.assertGreater(green, blue + 80)

    async def test_bad_variant_falls_back_to_base_and_drops_art_claim(self) -> None:
        bad_variant = self.root / "pig_ex2.png"
        bad_variant.write_bytes(b"this is not a png")
        base = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (30, 80, 230, 255)).save(base)
        recap = self._recap(
            bad_variant,
            fallback_image_path=base,
            image_name=bad_variant.name,
        )

        result = await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertTrue(result.used_fallback_image)
        fallback_data = yesterday_card_module.build_yesterday_card_data(
            recap,
            hero_path=base.resolve(),
            image_fallback=True,
        )
        self.assertEqual(
            fallback_data.outcome_text,
            "EX Lv.1 → 2 · 新介绍已解锁",
        )
        center = self._hero_center(fallback_data)
        with Image.open(BytesIO(result.data)) as rendered:
            red, green, blue = rendered.convert("RGB").getpixel(center)
        self.assertGreater(blue, red + 80)
        self.assertGreater(blue, green + 80)

    async def test_gif_card_preserves_frames_and_durations(self) -> None:
        gif_path = self.root / "pig.gif"
        frames = [
            Image.new("RGB", (120, 120), color)
            for color in ((230, 30, 30), (30, 210, 70), (30, 80, 230))
        ]
        try:
            frames[0].save(
                gif_path,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=[80, 100, 120],
                loop=0,
                disposal=2,
            )
        finally:
            for frame in frames:
                frame.close()
        recap = self._recap(gif_path, image_name=gif_path.name)

        result = await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual(result.image_format, "gif")
        data = yesterday_card_module.build_yesterday_card_data(
            recap,
            hero_path=gif_path.resolve(),
        )
        center = self._hero_center(data)
        with Image.open(BytesIO(result.data)) as rendered:
            self.assertTrue(rendered.is_animated)
            self.assertEqual(rendered.n_frames, 3)
            durations = []
            colors = set()
            for index in range(rendered.n_frames):
                rendered.seek(index)
                durations.append(rendered.info.get("duration"))
                colors.add(rendered.convert("RGB").getpixel(center))
        self.assertEqual(durations, [80, 100, 120])
        self.assertEqual(len(colors), 3)

    async def test_same_recap_hits_same_day_disk_cache(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            wraps=real_renderer,
        ) as render_mock:
            first = await yesterday_card_module.render_yesterday_recap_card(recap)
            second = await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual(render_mock.call_count, 1)
        self.assertEqual(first, second)
        stats = yesterday_card_module.get_yesterday_card_renderer_cache_stats()
        self.assertEqual(stats["final_entries"], 1)
        self.assertGreater(stats["final_bytes"], len(first.data))

    async def test_disk_cache_survives_renderer_memory_reset(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)
        first = await yesterday_card_module.render_yesterday_recap_card(recap)

        yesterday_card_module.clear_yesterday_card_renderer_caches()
        real_renderer = yesterday_card_module._render_yesterday_card_sync
        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            wraps=real_renderer,
        ) as render_mock:
            second = await yesterday_card_module.render_yesterday_recap_card(recap)

        render_mock.assert_not_called()
        self.assertEqual(first, second)

    async def test_date_rollover_removes_previous_day_cache(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)
        current_day = [dt.date(2026, 8, 25)]
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        with (
            patch.object(
                yesterday_card_module,
                "rollpig_today",
                side_effect=lambda: current_day[0],
            ),
            patch.object(
                yesterday_card_module,
                "_render_yesterday_card_sync",
                wraps=real_renderer,
            ) as render_mock,
        ):
            yesterday_card_module.clear_yesterday_card_renderer_caches()
            await yesterday_card_module.render_yesterday_recap_card(recap)
            old_dir = self.cache_dir / "2026-08-25"
            self.assertTrue(old_dir.is_dir())

            current_day[0] = dt.date(2026, 8, 26)
            await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual(render_mock.call_count, 2)
        self.assertFalse(old_dir.exists())
        self.assertTrue((self.cache_dir / "2026-08-26").is_dir())

    def test_same_day_cache_trims_oldest_files_to_size_limit(self) -> None:
        cache_dir = self.cache_dir / "2026-08-25"
        cache_dir.mkdir(parents=True)
        files = [cache_dir / f"{name}.cache" for name in ("old", "middle", "new")]
        for index, cache_file in enumerate(files, start=1):
            cache_file.write_bytes(bytes([index]) * 10)

        with (
            patch.object(
                yesterday_card_module,
                "YESTERDAY_CARD_DISK_CACHE_MAX_BYTES",
                25,
            ),
            patch.object(
                yesterday_card_module,
                "_yesterday_card_disk_cache_files",
                return_value=[
                    (files[0], 10, 1),
                    (files[1], 10, 2),
                    (files[2], 10, 3),
                ],
            ),
        ):
            yesterday_card_module._trim_yesterday_card_disk_cache(cache_dir)

        self.assertFalse(files[0].exists())
        self.assertTrue(files[1].exists())
        self.assertTrue(files[2].exists())
        self.assertLessEqual(
            sum(path.stat().st_size for path in cache_dir.iterdir()),
            25,
        )

    async def test_identical_concurrent_requests_share_one_render(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        def delayed_renderer(value: YesterdayRecap):
            time.sleep(0.1)
            return real_renderer(value)

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            side_effect=delayed_renderer,
        ) as render_mock:
            results = await asyncio.gather(
                *(yesterday_card_module.render_yesterday_recap_card(recap) for _ in range(5))
            )

        self.assertEqual(render_mock.call_count, 1)
        self.assertTrue(all(result == results[0] for result in results))

    async def test_cancelled_waiter_does_not_cancel_shared_render(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)
        render_started = threading.Event()
        allow_render = threading.Event()
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        def blocked_renderer(value: YesterdayRecap):
            render_started.set()
            if not allow_render.wait(timeout=5):
                raise TimeoutError("test render was not released")
            return real_renderer(value)

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            side_effect=blocked_renderer,
        ) as render_mock:
            cancelled_waiter = asyncio.create_task(
                yesterday_card_module.render_yesterday_recap_card(recap)
            )
            self.assertTrue(await asyncio.to_thread(render_started.wait, 2))
            surviving_waiter = asyncio.create_task(
                yesterday_card_module.render_yesterday_recap_card(recap)
            )
            await asyncio.sleep(0)
            cancelled_waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled_waiter
            allow_render.set()
            result = await surviving_waiter

        self.assertEqual(render_mock.call_count, 1)
        self.assertTrue(result.data.startswith(b"\x89PNG\r\n\x1a\n"))

    async def test_different_recap_content_does_not_share_cache_key(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        first_recap = self._recap(hero)
        second_recap = replace(first_recap, outcome_text="新猪入圈 · 图鉴已收录")
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            wraps=real_renderer,
        ) as render_mock:
            await yesterday_card_module.render_yesterday_recap_card(first_recap)
            await yesterday_card_module.render_yesterday_recap_card(second_recap)

        self.assertEqual(render_mock.call_count, 2)
        self.assertEqual(
            yesterday_card_module.get_yesterday_card_renderer_cache_stats()["final_entries"],
            2,
        )

    async def test_corrupt_disk_cache_is_removed_and_regenerated(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)
        cache_date, cache_key, _ = await asyncio.to_thread(
            yesterday_card_module._read_yesterday_card_cache_input,
            recap,
        )
        self.assertIsNotNone(cache_key)
        cache_dir = self.cache_dir / cache_date
        cache_file = yesterday_card_module._yesterday_card_cache_path(cache_dir, cache_key)
        cache_file.write_bytes(b"broken cache")
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            wraps=real_renderer,
        ) as render_mock:
            result = await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual(render_mock.call_count, 1)
        self.assertTrue(result.data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(cache_file.read_bytes().startswith(yesterday_card_module.YESTERDAY_CARD_CACHE_MAGIC))

    async def test_disk_cache_with_intact_signature_and_corrupt_body_is_regenerated(
        self,
    ) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)
        original = await yesterday_card_module.render_yesterday_recap_card(recap)
        cache_date, cache_key, _ = await asyncio.to_thread(
            yesterday_card_module._read_yesterday_card_cache_input,
            recap,
        )
        self.assertIsNotNone(cache_key)
        cache_dir = self.cache_dir / cache_date
        cache_file = yesterday_card_module._yesterday_card_cache_path(cache_dir, cache_key)
        payload = bytearray(cache_file.read_bytes())
        prefix_size = len(yesterday_card_module.YESTERDAY_CARD_CACHE_MAGIC)
        header_size = int.from_bytes(payload[prefix_size : prefix_size + 4], "big")
        image_start = prefix_size + 4 + header_size
        self.assertEqual(payload[image_start : image_start + 8], b"\x89PNG\r\n\x1a\n")
        payload[-1] ^= 0x01
        cache_file.write_bytes(payload)
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            wraps=real_renderer,
        ) as render_mock:
            regenerated = await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual(render_mock.call_count, 1)
        self.assertEqual(regenerated, original)
        self.assertNotEqual(cache_file.read_bytes(), bytes(payload))

    def test_cache_digest_rejects_corrupt_png_and_gif_bodies(self) -> None:
        for image_format, image_data in (
            ("png", b"\x89PNG\r\n\x1a\nvalid png body"),
            ("gif", b"GIF89avalid gif body"),
        ):
            with self.subTest(image_format=image_format):
                result = yesterday_card_module.YesterdayCardRenderResult(
                    data=image_data,
                    image_format=image_format,
                    renderer=f"test-{image_format}",
                    width=240,
                    height=240,
                    used_fallback_image=False,
                )
                payload = bytearray(
                    yesterday_card_module._serialize_yesterday_card_cache(result)
                )
                payload[-1] ^= 0x01

                with self.assertRaisesRegex(ValueError, "缓存正文摘要不匹配"):
                    yesterday_card_module._deserialize_yesterday_card_cache(
                        bytes(payload)
                    )

    async def test_hero_content_replacement_invalidates_same_path_cache(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (230, 30, 30, 255)).save(hero)
        recap = self._recap(hero)
        real_renderer = yesterday_card_module._render_yesterday_card_sync

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            wraps=real_renderer,
        ) as render_mock:
            first = await yesterday_card_module.render_yesterday_recap_card(recap)
            Image.new("RGBA", (240, 240), (30, 80, 230, 255)).save(hero)
            second = await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual(render_mock.call_count, 2)
        self.assertNotEqual(first.data, second.data)

    def test_renderer_asset_content_changes_cache_key(self) -> None:
        asset_root = self.root / "renderer-assets"
        asset_root.mkdir()
        asset = asset_root / "background.png"
        asset.write_bytes(b"first asset")
        recap = self._recap(None)

        with patch.object(yesterday_card_module._YESTERDAY_CARD_RENDERER, "root", asset_root):
            yesterday_card_module._yesterday_renderer_asset_signature.cache_clear()
            first_key = yesterday_card_module._yesterday_card_cache_key(recap)
            asset.write_bytes(b"second asset")
            second_key = yesterday_card_module._yesterday_card_cache_key(recap)

        self.assertNotEqual(first_key, second_key)

    async def test_failed_render_leaves_no_cache_or_inflight_task(self) -> None:
        hero = self.root / "pig.png"
        Image.new("RGBA", (240, 240), (28, 210, 70, 255)).save(hero)
        recap = self._recap(hero)

        with patch.object(
            yesterday_card_module,
            "_render_yesterday_card_sync",
            side_effect=RuntimeError("render failed"),
        ) as render_mock:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "render failed"):
                    await yesterday_card_module.render_yesterday_recap_card(recap)

        self.assertEqual(render_mock.call_count, 2)
        self.assertFalse(yesterday_card_module._yesterday_card_render_tasks)
        self.assertFalse(list(self.cache_dir.rglob("*.cache")))

    async def test_command_sends_new_recap_card(self) -> None:
        recap = self._recap(None)
        render_result = yesterday_card_module.YesterdayCardRenderResult(
            data=b"image-data",
            image_format="png",
            renderer="pillow-yesterday",
            width=720,
            height=900,
            used_fallback_image=False,
        )
        event = SimpleNamespace(user_id="user", message_id=123)
        build_mock = AsyncMock(return_value=recap)
        render_mock = AsyncMock(return_value=render_result)
        finish_mock = AsyncMock()

        with (
            patch.object(roll_handler_module, "get_event_group_id", return_value="100"),
            patch.object(roll_handler_module, "build_yesterday_recap", new=build_mock),
            patch.object(roll_handler_module, "render_yesterday_recap_card", new=render_mock),
            patch.object(roll_handler_module.cmd_yest, "finish", new=finish_mock),
        ):
            await roll_handler_module._handle_yesterday_pig(event)

        build_mock.assert_awaited_once_with("user", group_id="100", date_str=roll_handler_module.rollpig_date_str(-1))
        render_mock.assert_awaited_once_with(recap)
        finish_mock.assert_awaited_once()
        message = finish_mock.await_args.args[0]
        self.assertEqual([segment.type for segment in message], ["reply", "image"])

    async def test_command_render_failure_never_uses_legacy_card(self) -> None:
        recap = self._recap(None)
        event = SimpleNamespace(user_id="user", message_id=123)
        build_mock = AsyncMock(return_value=recap)
        render_mock = AsyncMock(side_effect=RuntimeError("broken renderer"))
        finish_mock = AsyncMock()
        legacy_render_mock = AsyncMock()

        with (
            patch.object(roll_handler_module, "get_event_group_id", return_value="100"),
            patch.object(roll_handler_module, "build_yesterday_recap", new=build_mock),
            patch.object(roll_handler_module, "render_yesterday_recap_card", new=render_mock),
            patch.object(roll_handler_module, "send_rendered_pig", new=legacy_render_mock),
            patch.object(roll_handler_module.cmd_yest, "finish", new=finish_mock),
        ):
            await roll_handler_module._handle_yesterday_pig(event)

        legacy_render_mock.assert_not_awaited()
        finish_mock.assert_awaited_once()
        message = finish_mock.await_args.args[0]
        self.assertEqual([segment.type for segment in message], ["reply", "text"])
        self.assertIn("昨日回顾卡生成失败", str(message))


if __name__ == "__main__":
    unittest.main()
