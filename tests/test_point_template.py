"""楼层规范与点位模板单测（纯业务层，不依赖数据库）。"""

from __future__ import annotations

import unittest

from db.models import POINT_TYPE
from services.point_template_service import (
    DEFAULT_POINT_TEMPLATES,
    Floor,
    FloorPlan,
    PointTemplate,
    TemplateSet,
    pick_test_floors,
)


class FloorTest(unittest.TestCase):
    def test_parse_basement_and_above(self) -> None:
        self.assertEqual(Floor.parse("B2"), Floor(-2))
        self.assertEqual(Floor.parse(" b1 "), Floor(-1))
        self.assertEqual(Floor.parse("03F"), Floor(3))
        self.assertEqual(Floor.parse("12"), Floor(12))

    def test_parse_invalid(self) -> None:
        for bad in ("", "0F", "设备层", "B0", "100F", "F"):
            with self.assertRaises(ValueError, msg=bad):
                Floor.parse(bad)

    def test_name_and_kind(self) -> None:
        self.assertEqual(Floor(-3).name, "B3")
        self.assertEqual(Floor(7).name, "7F")
        self.assertTrue(Floor(-3).is_basement)
        self.assertFalse(Floor(7).is_basement)
        self.assertEqual(Floor(-3).kind_label, "地下层")
        self.assertEqual(Floor(7).kind_label, "地上层")

    def test_from_counts_orders_basement_first(self) -> None:
        plan = FloorPlan.from_counts(2, 3)
        self.assertEqual(plan.names(), ["B2", "B1", "1F", "2F", "3F"])
        self.assertEqual(plan.bottom, Floor(-2))
        self.assertEqual(plan.top, Floor(3))

    def test_from_counts_rejects_bad_input(self) -> None:
        with self.assertRaises(ValueError):
            FloorPlan.from_counts(0, 0)
        with self.assertRaises(ValueError):
            FloorPlan.from_counts(-1, 3)
        with self.assertRaises(ValueError):
            FloorPlan.from_counts(0, 3, interval=2)
        with self.assertRaises(ValueError):
            FloorPlan.from_counts(0, 3, interval=5)

    def test_pick_rule_is_top_down_every_interval(self) -> None:
        floors = [Floor(level) for level in range(1, 13)]
        self.assertEqual(
            [floor.name for floor in pick_test_floors(floors, 3)],
            ["1F", "3F", "6F", "9F", "12F"],
        )
        self.assertEqual(
            [floor.name for floor in pick_test_floors(floors, 4)],
            ["1F", "4F", "8F", "12F"],
        )
        with self.assertRaises(ValueError):
            pick_test_floors(floors, 2)

    def test_bottom_and_top_always_required(self) -> None:
        plan = FloorPlan.from_counts(1, 5)
        self.assertEqual(plan.mark_label(Floor(-1)), "底层必测")
        self.assertEqual(plan.mark_label(Floor(5)), "顶层必测")
        self.assertTrue(plan.is_required(Floor(-1)))
        self.assertTrue(plan.is_required(Floor(5)))
        self.assertFalse(plan.is_required(Floor(3)))
        self.assertEqual(len(plan.selected), 3)  # B1 + 2F + 5F
        self.assertIn("底层/顶层必测", plan.rule_text())

    def test_add_remove_and_deduplicate(self) -> None:
        plan = FloorPlan.from_counts(0, 3)
        plan.add("5F")
        self.assertEqual(plan.names(), ["1F", "2F", "3F", "5F"])
        with self.assertRaises(ValueError):
            plan.add("5F")
        with self.assertRaises(ValueError):
            plan.add("设备层")
        plan.remove("3F")
        self.assertNotIn("3F", plan.names())
        with self.assertRaises(ValueError):
            plan.remove("9F")
        self.assertEqual(FloorPlan.from_names(["B1", "b1", "1F", "01F"]).names(), ["B1", "1F"])


class TemplateSetTest(unittest.TestCase):
    def test_default_is_9_fixed_plus_3_custom(self) -> None:
        templates = TemplateSet()
        self.assertEqual(len(templates.templates), 12)
        fixed = [item for item in templates.templates if not item.custom]
        custom = [item for item in templates.templates if item.custom]
        self.assertEqual(len(fixed), 9)
        self.assertEqual(len(custom), 3)
        names = templates.names()
        for expected in (
            "窗口", "走廊近端", "走廊中点", "走廊远端", "安全楼梯",
            "中厅", "VIP区", "转角", "人员密集区",
        ):
            self.assertIn(expected, names)
        self.assertEqual(names, [item.name for item in DEFAULT_POINT_TEMPLATES])
        self.assertTrue(all(item.point_type in POINT_TYPE for item in DEFAULT_POINT_TEMPLATES))

    def test_validate_rejects_duplicate_and_empty(self) -> None:
        with self.assertRaises(ValueError):
            TemplateSet([PointTemplate("窗口"), PointTemplate("窗口")]).validate()
        with self.assertRaises(ValueError):
            TemplateSet([PointTemplate("  ")]).validate()
        with self.assertRaises(ValueError):
            TemplateSet([]).validate()
        with self.assertRaises(ValueError):
            TemplateSet([PointTemplate("A", "unknown")]).validate()

    def test_rename_set_type_add_remove(self) -> None:
        templates = TemplateSet()
        templates.rename(0, "靠窗")
        self.assertEqual(templates.names()[0], "靠窗")
        with self.assertRaises(ValueError):
            templates.rename(0, "走廊中点")
        templates.set_type(0, "corridor")
        self.assertEqual(templates.templates[0].point_type, "corridor")
        with self.assertRaises(ValueError):
            templates.set_type(0, "unknown")
        templates.add("会议室", "public", "3F 东侧")
        self.assertTrue(templates.templates[-1].custom)
        with self.assertRaises(ValueError):
            TemplateSet().add("窗口")
        removed = templates.remove(len(templates.templates) - 1)
        self.assertEqual(removed.name, "会议室")
        templates.reset()
        self.assertEqual(len(templates.templates), 12)

    def test_must_keep_at_least_one(self) -> None:
        templates = TemplateSet([PointTemplate("唯一")])
        with self.assertRaises(ValueError):
            templates.remove(0)

    def test_rows_are_pending_records(self) -> None:
        rows = TemplateSet([PointTemplate("A", "indoor")]).rows(7, "3F")
        self.assertEqual(rows[0]["project_id"], 7)
        self.assertEqual(rows[0]["floor"], "3F")
        self.assertEqual(rows[0]["point_name"], "A")
        self.assertEqual(rows[0]["test_status"], "pending")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

