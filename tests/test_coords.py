"""坐标转换测试：WGS84 / GCJ-02 / BD-09 往返精度与非法输入。"""

from __future__ import annotations

import math
import unittest

from services.coords import (
    apply_offset,
    bd09_to_gcj02,
    gcj02_to_bd09,
    gcj02_to_wgs84,
    out_of_china,
    wgs84_to_gcj02,
)

BEIJING_WGS84 = (39.908823, 116.397470)
LONDON_WGS84 = (51.507351, -0.127758)


class CoordsTest(unittest.TestCase):
    def test_china_bounds(self) -> None:
        self.assertFalse(out_of_china(*BEIJING_WGS84))
        self.assertTrue(out_of_china(*LONDON_WGS84))
        self.assertTrue(out_of_china(100.0, 0.0))
        self.assertTrue(out_of_china(float("nan"), 116.0))

    def test_wgs84_gcj02_round_trip(self) -> None:
        gcj = wgs84_to_gcj02(*BEIJING_WGS84)
        assert gcj is not None
        self.assertNotAlmostEqual(gcj[0], BEIJING_WGS84[0], places=4)
        back = gcj02_to_wgs84(*gcj)
        assert back is not None
        self.assertAlmostEqual(back[0], BEIJING_WGS84[0], places=6)
        self.assertAlmostEqual(back[1], BEIJING_WGS84[1], places=6)

    def test_bd09_gcj02_round_trip(self) -> None:
        gcj = wgs84_to_gcj02(*BEIJING_WGS84)
        assert gcj is not None
        bd = gcj02_to_bd09(*gcj)
        assert bd is not None
        back = bd09_to_gcj02(*bd)
        assert back is not None
        self.assertAlmostEqual(back[0], gcj[0], places=6)
        self.assertAlmostEqual(back[1], gcj[1], places=6)

    def test_outside_china_is_not_shifted(self) -> None:
        self.assertEqual(wgs84_to_gcj02(*LONDON_WGS84), LONDON_WGS84)
        self.assertEqual(gcj02_to_wgs84(*LONDON_WGS84), LONDON_WGS84)

    def test_apply_offset_to_wgs84(self) -> None:
        self.assertEqual(apply_offset(*BEIJING_WGS84, "wgs84"), BEIJING_WGS84)
        gcj = wgs84_to_gcj02(*BEIJING_WGS84)
        assert gcj is not None
        back = apply_offset(*gcj, "gcj02")
        assert back is not None
        self.assertAlmostEqual(back[0], BEIJING_WGS84[0], places=6)
        self.assertAlmostEqual(back[1], BEIJING_WGS84[1], places=6)

        bd = gcj02_to_bd09(*gcj)
        assert bd is not None
        back_bd = apply_offset(*bd, "bd09")
        assert back_bd is not None
        self.assertAlmostEqual(back_bd[0], BEIJING_WGS84[0], places=6)
        self.assertAlmostEqual(back_bd[1], BEIJING_WGS84[1], places=6)

    def test_image_and_invalid_input_return_none(self) -> None:
        self.assertIsNone(apply_offset(*BEIJING_WGS84, "image"))
        self.assertIsNone(apply_offset(*BEIJING_WGS84, "unknown"))
        self.assertIsNone(wgs84_to_gcj02(91.0, 116.0))
        self.assertIsNone(gcj02_to_wgs84(39.0, 181.0))
        self.assertIsNone(gcj02_to_bd09("x", 116.0))
        self.assertIsNone(bd09_to_gcj02(39.0, float("inf")))
        self.assertTrue(math.isfinite(BEIJING_WGS84[0]))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
