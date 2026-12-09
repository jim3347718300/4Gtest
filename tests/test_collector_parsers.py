"""频点换算 / 文本工具 / getprop 解析的单元测试（纯函数，不起 adb）。"""

from __future__ import annotations

import unittest

from collector.parsers.earfcn import (
    band_from_earfcn,
    band_label,
    bandwidth_from_khz,
    earfcn_to_dl_mhz,
    earfcn_ul_from_dl,
    nr_arfcn_to_mhz,
    nr_band_label,
)
from collector.parsers.props import (
    first_slot,
    network_type_label,
    parse_getprop,
    sim_slot_state,
)
from collector.parsers.text_utils import (
    find_block,
    norm_plmn,
    operator_from_plmn,
    slice_braces,
    to_float,
    to_int,
)
from tests.collector_fixtures import load_fixture


class EarfcnTest(unittest.TestCase):
    def test_band_from_earfcn(self) -> None:
        self.assertEqual(band_from_earfcn(38950), "B40")
        self.assertEqual(band_from_earfcn(39148), "B40")
        self.assertEqual(band_from_earfcn(1300), "B3")
        self.assertIsNone(band_from_earfcn(154570))
        self.assertIsNone(band_from_earfcn(None))

    def test_band_label(self) -> None:
        self.assertEqual(band_label(40), "B40")
        self.assertEqual(band_label("B3"), "B3")
        self.assertEqual(band_label("n41"), "n41")
        self.assertEqual(band_label("41"), "B41")
        self.assertIsNone(band_label(None))

    def test_bandwidth_from_khz(self) -> None:
        self.assertEqual(bandwidth_from_khz(20000), 20.0)
        self.assertEqual(bandwidth_from_khz(15000), 15.0)
        self.assertIsNone(bandwidth_from_khz(2147483647))
        self.assertIsNone(bandwidth_from_khz(500))

    def test_earfcn_frequency_and_ul(self) -> None:
        self.assertEqual(earfcn_to_dl_mhz(1300), 1815.0)
        self.assertEqual(earfcn_to_dl_mhz(38950), 2330.0)
        self.assertEqual(earfcn_ul_from_dl(1300), 19300)  # B3 FDD 上下行错开 18000
        self.assertEqual(earfcn_ul_from_dl(38950), 38950)  # B40 TDD 同频
        self.assertIsNone(earfcn_ul_from_dl(None))

    def test_nr_arfcn(self) -> None:
        self.assertAlmostEqual(nr_arfcn_to_mhz(504990), 2524.95, places=2)
        self.assertEqual(nr_band_label(504990), "n41")
        self.assertEqual(nr_band_label(636666), "n78")


class TextUtilsTest(unittest.TestCase):
    def test_to_int_filters_dummy_values(self) -> None:
        self.assertEqual(to_int("42"), 42)
        self.assertEqual(to_int("-85"), -85)
        self.assertIsNone(to_int("[****]"))
        self.assertIsNone(to_int("2147483647"))
        self.assertIsNone(to_int("null"))
        self.assertIsNone(to_int(""))
        self.assertEqual(to_int(None, 7), 7)

    def test_to_float(self) -> None:
        self.assertEqual(to_float("-8.5"), -8.5)
        self.assertIsNone(to_float("2147483647"))

    def test_plmn(self) -> None:
        self.assertEqual(norm_plmn("46000,"), (460, "00"))
        self.assertEqual(norm_plmn("46015"), (460, "15"))
        self.assertEqual(norm_plmn("460"), (None, None))
        self.assertEqual(operator_from_plmn("46000"), "cmcc")
        self.assertEqual(operator_from_plmn("46001"), "cucc")
        self.assertEqual(operator_from_plmn("46011"), "ctcc")
        self.assertEqual(operator_from_plmn("46015"), "cbnet")
        self.assertEqual(operator_from_plmn("46020"), "cbnet")
        self.assertEqual(operator_from_plmn("31001"), "other")

    def test_slice_nested_braces(self) -> None:
        text = "mCsgInfo={} mAdditionalPlmns={} mEnd=x"
        inner, end = slice_braces(text, text.index("{"))
        self.assertEqual(inner, "")
        self.assertEqual(text[end], "}")
        block = find_block("x=A{b={c=1} d=2}e", "x=A")
        self.assertEqual(block, "b={c=1} d=2")


class PropsTest(unittest.TestCase):
    def test_parse_getprop_fixture(self) -> None:
        props = parse_getprop(load_fixture("getprop_vivo_v2309a.txt"))
        self.assertEqual(props["ro.product.manufacturer"], "vivo")
        self.assertEqual(props["ro.product.model"], "V2309A")
        self.assertEqual(props["ro.build.version.sdk"], "37")

    def test_first_slot_and_label(self) -> None:
        self.assertEqual(first_slot("LTE,Unknown"), "LTE")
        self.assertEqual(first_slot("46000,"), "46000")
        self.assertIsNone(first_slot(",Unknown"))
        self.assertEqual(network_type_label("LTE,Unknown"), "4G")
        self.assertEqual(network_type_label("NR_SA"), "5G SA")
        self.assertEqual(sim_slot_state("LOADED,ABSENT"), "LOADED")
        self.assertEqual(sim_slot_state("LOADED,ABSENT", slot=1), "ABSENT")


if __name__ == "__main__":
    unittest.main()
