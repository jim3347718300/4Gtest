"""dumpsys telephony.registry 解析测试（真机打码报文 + 构造未打码报文）。"""

from __future__ import annotations

import unittest

from collector.merge import extract_metrics, missing_fields
from collector.parsers.registry import (
    parse_cell_identity,
    parse_cell_info,
    parse_registry,
    parse_signal_strength,
)
from tests.collector_fixtures import load_fixture


class VivoMaskedRegistryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.snapshot = parse_registry(load_fixture("registry_vivo_v2309a.txt"))

    def test_two_phones(self) -> None:
        self.assertEqual([p.phone_id for p in self.snapshot.phones], [0, 1])
        self.assertEqual(self.snapshot.active_data_sub_id, 4)
        self.assertEqual(self.snapshot.default_phone_id, 0)

    def test_serving_phone_is_lte(self) -> None:
        phone = self.snapshot.serving_phone()
        self.assertIsNotNone(phone)
        assert phone is not None
        self.assertEqual(phone.phone_id, 0)
        self.assertTrue(phone.lte_in_service)
        self.assertEqual(phone.service.data_rat, "LTE")
        self.assertEqual(phone.service.data_reg_state, "IN_SERVICE")

    def test_signal_strength(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        self.assertEqual(phone.signal.rsrp, -91.0)
        self.assertEqual(phone.signal.rsrq, -7.0)
        self.assertEqual(phone.signal.sinr, 24.0)
        self.assertEqual(phone.signal.rssi, -85.0)
        self.assertEqual(phone.signal.level, 4)
        self.assertEqual(phone.signal.ta, 0)

    def test_identity_masked_but_band_kept(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        identity = phone.best_identity
        self.assertIsNotNone(identity)
        assert identity is not None
        self.assertIsNone(identity.pci)
        self.assertIsNone(identity.ci)
        self.assertIsNone(identity.enb_id)
        self.assertTrue(identity.masked)
        self.assertEqual(identity.band, "B40")
        self.assertEqual(identity.mcc, 460)
        self.assertEqual(identity.mnc, "00")
        self.assertEqual(identity.bandwidth_mhz, 20.0)

    def test_earfcn_and_band(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        self.assertEqual(phone.earfcn, 39148)
        self.assertEqual(phone.band, "B40")
        self.assertEqual(phone.service.bandwidth_mhz, 20.0)
        self.assertEqual(phone.service.operator_plmn, "46000")

    def test_cell_info_neighbors(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        self.assertEqual(len(phone.cells), 8)
        self.assertEqual(len(phone.neighbor_cells), 7)
        serving = phone.serving_cell
        self.assertIsNotNone(serving)
        assert serving is not None
        self.assertTrue(serving.registered)
        self.assertEqual(serving.signal.rsrp, -87.0)

    def test_call_and_radio(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        self.assertEqual(phone.call.call_state, 0)
        self.assertTrue(phone.call.idle)
        self.assertEqual(phone.radio_power, 1)
        self.assertEqual(phone.display_network, "LTE")



class OpenRegistryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.snapshot = parse_registry(load_fixture("registry_lte_open.txt"))

    def test_identity_unmasked(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        identity = phone.best_identity
        assert identity is not None
        self.assertEqual(identity.pci, 42)
        self.assertEqual(identity.ci, 139814401)
        self.assertEqual(identity.enb_id, 139814401 >> 8)
        self.assertEqual(identity.tac, 5941)
        self.assertEqual(identity.earfcn, 1300)
        self.assertEqual(identity.band, "B3")
        self.assertEqual(identity.bandwidth_mhz, 15.0)
        self.assertEqual((identity.mcc, identity.mnc), (460, "01"))
        self.assertFalse(identity.masked)

    def test_neighbor_identity(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        self.assertEqual(len(phone.cells), 2)
        self.assertEqual(phone.neighbor_cells[0].identity.pci, 43)
        self.assertEqual(phone.neighbor_cells[0].signal.rsrp, -105.0)

    def test_signal_and_call(self) -> None:
        phone = self.snapshot.serving_phone()
        assert phone is not None
        self.assertEqual(phone.signal.rsrp, -95.0)
        self.assertEqual(phone.signal.rsrq, -10.0)
        self.assertEqual(phone.signal.sinr, 12.0)
        self.assertEqual(phone.signal.cqi, 9)
        self.assertEqual(phone.signal.ta, 12)

    def test_metrics_plmn(self) -> None:
        metrics = extract_metrics(self.snapshot)
        assert metrics is not None
        self.assertEqual(metrics.pci, 42)
        self.assertEqual(metrics.plmn, "46001")
        self.assertEqual(metrics.operator, "cucc")
        self.assertEqual(metrics.earfcn, 1300)
        self.assertEqual(metrics.network_mode, "LTE")


class RegistryEdgeCaseTest(unittest.TestCase):
    def test_empty_text(self) -> None:
        snapshot = parse_registry("")
        self.assertEqual(snapshot.phones, [])
        self.assertIsNone(snapshot.serving_phone())
        self.assertIsNone(extract_metrics(snapshot))

    def test_masked_identity_helper(self) -> None:
        identity = parse_cell_identity(
            "CellIdentityLte:{ mCi=[****] mPci=[****] mBands=[40] mMcc=460 mMnc=00 }"
        )
        assert identity is not None
        self.assertTrue(identity.masked)
        self.assertEqual(identity.band, "B40")

    def test_signal_ignores_dummy_values(self) -> None:
        signal = parse_signal_strength(
            "mLte=CellSignalStrengthLte: rssi=2147483647 rsrp=2147483647 rsrq=2147483647 "
            "rssnr=2147483647 cqi=0 ta=2147483647 level=0"
        )
        self.assertIsNone(signal.rsrp)
        self.assertIsNone(signal.sinr)
        self.assertIsNone(signal.cqi)
        self.assertFalse(signal.valid)

    def test_cell_info_empty(self) -> None:
        self.assertEqual(parse_cell_info("[]"), [])
        self.assertEqual(parse_cell_info(""), [])


if __name__ == "__main__":
    unittest.main()

    def test_history_parsed(self) -> None:
        self.assertGreater(len(self.snapshot.history), 0)
        self.assertTrue(self.snapshot.history[0].name.startswith("notify"))
        self.assertIsNotNone(self.snapshot.history[0].timestamp)

    def test_metrics_and_missing(self) -> None:
        metrics = extract_metrics(self.snapshot, index=3)
        self.assertIsNotNone(metrics)
        assert metrics is not None
        self.assertTrue(metrics.valid)
        self.assertEqual(metrics.index, 3)
        self.assertEqual(metrics.band, "B40")
        self.assertIsNone(metrics.pci)
        missing = missing_fields([metrics])
        for field in ("pci", "ci", "enb_id", "tac", "neighbors.pci", "tx_power", "bler"):
            self.assertIn(field, missing)
