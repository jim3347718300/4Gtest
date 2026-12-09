"""实时快照单测：新增的运营商/小区标识/频段双工/曲线取值口径。"""

from __future__ import annotations

import unittest
import time
from datetime import datetime
from dataclasses import replace
from types import SimpleNamespace

from collector.merge import NeighborSample, SampleMetrics, _apply_cell_dump
from collector.parsers.cellinfo_json import parse_cell_dump
from collector.parsers.earfcn import band_from_earfcn, earfcn_to_dl_mhz
from services.monitor_service import LiveNeighbor, LiveSnapshot, MonitorService
from tests.collector_fixtures import load_fixture


def make_snapshot(**overrides) -> LiveSnapshot:
    data = {"serial": "ABC123", "captured_at": "2026-12-08 10:00:00"}
    data.update(overrides)
    return LiveSnapshot(**data)


def make_metrics(**overrides) -> SampleMetrics:
    data = {
        "index": 0,
        "captured_at": datetime(2026, 12, 8, 10, 0, 0),
        "valid": True,
        "in_service": True,
        "network_mode": "LTE",
        "rsrp": -85.0,
        "rsrq": -9.0,
        "sinr": 15.0,
        "rssi": -55.0,
        "level": 4,
        "pci": 100,
        "ci": 74565,
        "enb_id": 291,
        "tac": 1234,
        "earfcn": 1650,
        "band": "B3",
        "bandwidth": 20.0,
        "ta": 5,
        "mcc": 460,
        "mnc": "01",
        "plmn": "46001",
        "call_state": 2,
    }
    data.update(overrides)
    return SampleMetrics(**data)


def snapshot_from(metrics: SampleMetrics, **kwargs) -> LiveSnapshot:
    """直接调用 _snapshot（不碰数据库 / 事件检测）。"""
    service = MonitorService.__new__(MonitorService)
    params = {"project_id": None, "point_id": None, "events": [], "persist_error": ""}
    params.update(kwargs)
    return MonitorService._snapshot(service, "ABC123", metrics, **params)


class SnapshotIdentityTest(unittest.TestCase):
    def test_operator_and_plmn(self) -> None:
        snapshot = snapshot_from(make_metrics())
        self.assertEqual(snapshot.operator_code, "cucc")
        self.assertEqual(snapshot.operator_label, "中国联通")
        self.assertEqual(snapshot.plmn_text, "46001")
        self.assertEqual(snapshot.mcc_text, "460")
        self.assertEqual(snapshot.mnc_text, "01")

    def test_plmn_falls_back_to_mcc_mnc(self) -> None:
        snapshot = make_snapshot(mcc=460, mnc="00")
        self.assertEqual(snapshot.plmn_text, "46000")
        self.assertEqual(make_snapshot().plmn_text, "—")
        self.assertEqual(make_snapshot().mcc_text, "—")
        self.assertEqual(make_snapshot().mnc_text, "—")
        self.assertEqual(make_snapshot().operator_label, "—")

    def test_unknown_operator_keeps_code(self) -> None:
        self.assertEqual(make_snapshot(operator_code="other").operator_label, "其他")
        self.assertEqual(make_snapshot(operator_code="weird").operator_label, "weird")

    def test_cbnet_operator_and_unknown_plmn_are_not_just_other(self) -> None:
        snapshot = snapshot_from(
            make_metrics(mnc="15", plmn="46015", operator_alpha="中国广电")
        )
        self.assertEqual(snapshot.operator_code, "cbnet")
        self.assertEqual(snapshot.operator_label, "中国广电")
        # rRplmn 缺失时仍能用 MCC/MNC 识别广电
        fallback = snapshot_from(make_metrics(plmn=None, mcc=460, mnc="15"))
        self.assertEqual(fallback.operator_code, "cbnet")
        self.assertEqual(fallback.operator_label, "中国广电")
        unknown = make_snapshot(operator_code="other", plmn="46099")
        self.assertEqual(unknown.operator_label, "其他（46099）")

    def test_eci_text(self) -> None:
        self.assertEqual(snapshot_from(make_metrics()).eci_text, "74565（291-69）")
        self.assertEqual(make_snapshot(ci=70000).eci_text, "70000")
        self.assertEqual(make_snapshot().eci_text, "—")


class SnapshotBandTest(unittest.TestCase):
    def test_freq_text(self) -> None:
        snapshot = snapshot_from(make_metrics())
        self.assertEqual(snapshot.freq_text, f"{earfcn_to_dl_mhz(1650):g} MHz")
        self.assertEqual(make_snapshot().freq_text, "—")

    def test_band_duplex_and_cell_type(self) -> None:
        fdd = snapshot_from(make_metrics())
        self.assertEqual(fdd.duplex, "FDD")
        self.assertEqual(fdd.band_text, "B3 FDD")
        self.assertEqual(fdd.cell_type_text, "LTE FDD")
        self.assertEqual(fdd.bandwidth_text, "20 MHz")

        tdd = snapshot_from(make_metrics(band="B40", earfcn=38950, bandwidth=20.0))
        self.assertEqual(tdd.duplex, "TDD")
        self.assertEqual(tdd.band_text, "B40 TDD")
        self.assertEqual(tdd.cell_type_text, "LTE TDD")

        empty = make_snapshot()
        self.assertIsNone(empty.duplex)
        self.assertEqual(empty.band_text, "—")
        self.assertEqual(empty.cell_type_text, "LTE")
        self.assertEqual(empty.bandwidth_text, "—")


class SnapshotAccessorTest(unittest.TestCase):
    def test_value_of(self) -> None:
        snapshot = snapshot_from(make_metrics())
        self.assertEqual(snapshot.value_of("rsrp"), -85.0)
        self.assertEqual(snapshot.value_of("pci"), 100.0)
        self.assertEqual(snapshot.value_of("bandwidth"), 20.0)
        self.assertIsNone(snapshot.value_of("band"))  # 文本字段不进曲线
        self.assertIsNone(snapshot.value_of("in_service"))  # 布尔量不进曲线
        self.assertIsNone(snapshot.value_of("不存在"))
        self.assertIsNone(make_snapshot().value_of("rsrp"))

    def test_metric_text(self) -> None:
        snapshot = snapshot_from(make_metrics())
        self.assertEqual(snapshot.metric_text("rsrp"), "-85")
        self.assertEqual(snapshot.metric_text("band"), "B3")
        self.assertEqual(snapshot.metric_text("pci"), "100")
        self.assertEqual(snapshot.metric_text("ta"), "5")
        self.assertEqual(make_snapshot().metric_text("rsrp"), "—")

    def test_call_and_service_labels(self) -> None:
        self.assertEqual(snapshot_from(make_metrics()).call_label, "通话中")
        self.assertEqual(make_snapshot(call_state=1).call_label, "响铃")
        self.assertEqual(make_snapshot(call_state=0).call_label, "空闲")
        self.assertEqual(make_snapshot(call_state=9).call_label, "—")
        self.assertEqual(make_snapshot(in_service=True).in_service_text, "已驻网")
        self.assertEqual(make_snapshot(in_service=False).in_service_text, "脱网")
        self.assertEqual(make_snapshot().in_service_text, "未知")



class SnapshotNeighborTest(unittest.TestCase):
    def test_neighbor_rssi_and_sorting(self) -> None:
        metrics = make_metrics(
            neighbors=[
                NeighborSample(pci=250, earfcn=38950, rsrp=-105.0, rsrq=-14.0, rssi=-80.0),
                NeighborSample(pci=101, earfcn=1650, rsrp=-95.0, rsrq=-11.0, rssi=-65.0),
                NeighborSample(pci=None, earfcn=None, rsrp=-70.0),  # 打码邻区：只剩电平
            ]
        )
        snapshot = snapshot_from(metrics)
        self.assertEqual([item.pci for item in snapshot.neighbors], [101, 250])
        self.assertEqual(snapshot.masked_neighbors, 1)
        first = snapshot.neighbors[0]
        self.assertEqual(first.rssi, -65.0)
        self.assertEqual(first.rssi_text, "-65")
        self.assertEqual(first.band, band_from_earfcn(1650))
        self.assertTrue(first.same_freq)
        self.assertFalse(snapshot.neighbors[1].same_freq)
        self.assertEqual(snapshot.neighbors[1].rssi_text, "-80")

    def test_masked_neighbors_are_filtered(self) -> None:
        """PCI 为空的邻区不展示（会被误当成真实邻区），只统计数量。"""
        metrics = make_metrics(
            pci=None,
            ci=None,
            neighbors=[
                NeighborSample(pci=None, earfcn=None, rsrp=-88.0),
                NeighborSample(pci=None, earfcn=None, rsrp=-99.0),
            ],
        )
        snapshot = snapshot_from(metrics)
        self.assertEqual(snapshot.neighbors, ())
        self.assertEqual(snapshot.masked_neighbors, 2)

    def test_masked_neighbors_zero_when_all_identified(self) -> None:
        snapshot = snapshot_from(
            make_metrics(neighbors=[NeighborSample(pci=101, earfcn=1650, rsrp=-95.0)])
        )
        self.assertEqual(snapshot.masked_neighbors, 0)

    def test_strong_interferer_flagged(self) -> None:
        metrics = make_metrics(
            rsrp=-100.0,
            sinr=2.0,
            neighbors=[NeighborSample(pci=101, earfcn=1650, rsrp=-92.0, rssi=-60.0)],
        )
        snapshot = snapshot_from(metrics)
        self.assertTrue(snapshot.neighbors[0].strong_interference)

    def test_live_neighbor_texts(self) -> None:
        plain = LiveNeighbor(pci=1, earfcn=1650, band="B3", rsrp=-90.0, rsrq=-10.0)
        self.assertEqual(plain.rssi_text, "—")
        with_rssi = LiveNeighbor(pci=1, earfcn=1650, band="B3", rsrp=-90.0, rsrq=-10.0, rssi=-70.0)
        self.assertEqual(with_rssi.rssi_text, "-70")


class FakeDeviceService:
    """MonitorService 的设备替身：可控制 APK 通道返回值并统计调用次数。"""

    def __init__(
        self,
        metrics: SampleMetrics,
        *,
        dump=None,
        dump_error: str = "",
        use_apk: bool = True,
    ) -> None:
        self.metrics_value = metrics
        self.dump = dump
        self.dump_error = dump_error
        self.use_apk = use_apk
        self.dump_calls = 0
        self.metrics_dumps: list[object] = []

    SERIAL = "ABC123"

    def list_entries(self):
        return [SimpleNamespace(serial=self.SERIAL, state="device", is_wireless=False)]

    def metrics(self, _serial: str, *, cell_dump=None) -> SampleMetrics:
        self.metrics_dumps.append(cell_dump)
        metrics = replace(self.metrics_value, neighbors=list(self.metrics_value.neighbors))
        if cell_dump is not None:
            _apply_cell_dump(metrics, cell_dump)
        return metrics

    def cell_dump(self, _serial: str, *, foreground: bool = False):
        self.dump_calls += 1
        self.foreground_calls = getattr(self, "foreground_calls", 0) + int(foreground)
        return self.dump, self.dump_error


def build_service(fake: FakeDeviceService, **kwargs) -> MonitorService:
    return MonitorService(
        None,  # type: ignore[arg-type]
        fake,  # type: ignore[arg-type]
        sample_service=SimpleNamespace(record_events=lambda *args, **kwargs: 0),
        **kwargs,
    )


class MonitorApkChannelTest(unittest.TestCase):
    """实时采样接入辅助 APK：真实 PCI/CI/邻区 + 5 秒缓存 + 失败降级。"""

    @staticmethod
    def _dump():
        return parse_cell_dump(load_fixture("cellinfo_dump.json"))

    def test_apk_dump_fills_identity_and_neighbors(self) -> None:
        # 打码机型：registry 的 PCI/CI 为空、邻区只有电平没有 PCI
        masked = make_metrics(pci=None, ci=None, enb_id=None, tac=None, neighbors=[])
        fake = FakeDeviceService(masked, dump=self._dump())
        snapshot = build_service(fake).sample(persist=False)

        self.assertEqual(snapshot.pci, 42)
        self.assertEqual(snapshot.ci, 139814401)
        self.assertEqual(snapshot.identity_source, "apk")
        self.assertEqual(snapshot.identity_source_text, "辅助 APK")
        self.assertEqual([item.pci for item in snapshot.neighbors], [43, 57])
        self.assertEqual([item.earfcn for item in snapshot.neighbors], [39148, 38950])
        self.assertTrue(snapshot.neighbors[0].same_freq)
        self.assertTrue(snapshot.apk_captured_at)
        self.assertEqual(snapshot.apk_error, "")
        self.assertIs(fake.metrics_dumps[0], fake.dump)

    def test_apk_dump_is_cached_for_five_seconds(self) -> None:
        fake = FakeDeviceService(make_metrics(), dump=self._dump())
        service = build_service(fake)

        first = service.sample(persist=False)
        second = service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 1)
        self.assertEqual(first.apk_captured_at, second.apk_captured_at)

        service.apk_refresh_s = 0.0  # 0 秒 TTL = 每次都重读
        service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 2)

    def test_first_read_uses_foreground_for_fresh_gnss(self) -> None:
        masked = make_metrics(pci=None, ci=None, enb_id=None, tac=None, neighbors=[])
        fake = FakeDeviceService(masked, dump=self._dump())
        service = build_service(fake)
        snapshot = service.sample(persist=False)
        self.assertEqual(fake.foreground_calls, 1)
        self.assertTrue(snapshot.gnss_fix)
        self.assertEqual(snapshot.gnss_coordinate_text, "30.123456, 120.123456")

        # 5 秒缓存内不再读 APK
        service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 1)

        # 缓存过期后 20 秒内仍走广播，避免每次刷新都等 Activity
        service._dump_cache = None
        service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 2)
        self.assertEqual(fake.foreground_calls, 1)

    def test_service_source_skips_foreground_activity(self) -> None:
        """手机端持续定位供数时，广播 dump 已新鲜，不再每 20 秒等 Activity。"""
        dump = self._dump()
        assert dump.gnss is not None
        dump.gnss.source = "service"
        fake = FakeDeviceService(make_metrics(), dump=dump)
        service = build_service(fake)
        service._gnss_at = time.monotonic()  # 模拟前台刷新刚做完

        snapshot = service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 1)
        self.assertEqual(fake.foreground_calls, 0)
        self.assertEqual(snapshot.gnss_source, "service")
        self.assertEqual(snapshot.gnss_source_text, "手机持续定位")
        self.assertIn("持续定位", snapshot.gnss_status_text)

        # 缓存过期后仍应走广播：_gnss_at 被 service 来源刷新，20 秒内不切 Activity
        service._dump_cache = None
        service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 2)
        self.assertEqual(fake.foreground_calls, 0)

    def test_service_probe_failure_does_not_break_sampling(self) -> None:
        """只读探测失败（dump 为空）时照常返回 registry 快照。"""
        fake = FakeDeviceService(
            make_metrics(),
            dump=None,
            dump_error="辅助 APK 返回空（手机可能已锁屏）",
        )
        service = build_service(fake)
        service._gnss_at = time.monotonic()
        snapshot = service.sample(persist=False)
        self.assertEqual(fake.foreground_calls, 0)
        self.assertIsNone(snapshot.gnss)
        self.assertIn("返回空", snapshot.gnss_status_text)

    def test_apk_failure_keeps_registry_and_records_reason(self) -> None:
        metrics = make_metrics(
            neighbors=[NeighborSample(pci=101, earfcn=1650, rsrp=-96.0, rsrq=-10.0)]
        )
        fake = FakeDeviceService(metrics, dump=None, dump_error="辅助 APK 未安装（PCI/CI 将留空）")
        service = build_service(fake)

        snapshot = service.sample(persist=False)
        self.assertIn("未安装", snapshot.apk_error)
        self.assertEqual(snapshot.apk_captured_at, "")
        self.assertEqual(snapshot.pci, 100)  # registry 原值保留
        self.assertEqual([item.pci for item in snapshot.neighbors], [101])

        service.sample(persist=False)  # 失败结果 10 秒内不重复打 APK
        self.assertEqual(fake.dump_calls, 1)
        service.apk_refresh_s = 0.0
        service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 1)

        assert service._dump_cache is not None
        service._dump_cache.at -= 11.0  # 退避窗口（10 秒）过后再试
        service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 2)

    def test_apk_drop_keeps_last_identity_and_neighbors(self) -> None:
        """锁屏后 APK 返回空：沿用上一帧真实 PCI/CI/邻区，并说明数据不是刚刚读的。"""
        masked = make_metrics(pci=None, ci=None, enb_id=None, tac=None, neighbors=[])
        fake = FakeDeviceService(masked, dump=self._dump())
        service = build_service(fake)

        first = service.sample(persist=False)
        self.assertEqual(first.identity_source, "apk")
        self.assertEqual([item.pci for item in first.neighbors], [43, 57])
        self.assertEqual(first.identity_note, "")

        fake.dump = None
        fake.dump_error = "辅助 APK 返回空（手机可能已锁屏）"
        service.apk_refresh_s = 0.0  # 不复用成功缓存，逼着重新读一次 APK
        second = service.sample(persist=False)

        self.assertEqual(second.pci, 42)
        self.assertEqual(second.ci, 139814401)
        self.assertEqual(second.identity_source, "apk_cached")
        self.assertEqual(second.identity_source_text, "辅助 APK（缓存）")
        self.assertEqual([item.pci for item in second.neighbors], [43, 57])
        self.assertIn("辅助 APK 未就绪", second.identity_note)
        self.assertIn(first.captured_at[-8:], second.identity_note)
        self.assertIn("返回空", second.apk_error)

        # 解锁后 APK 恢复：立刻回到实时值，缓存提示消失
        fake.dump = self._dump()
        fake.dump_error = ""
        assert service._dump_cache is not None
        service._dump_cache.at -= 11.0  # 跳过失败退避窗口
        recovered = service.sample(persist=False)
        self.assertEqual(recovered.identity_source, "apk")
        self.assertEqual(recovered.identity_note, "")
        self.assertEqual([item.pci for item in recovered.neighbors], [43, 57])

    def test_sticky_identity_expires_after_hold_window(self) -> None:
        """超过保持窗口就不再拿旧值冒充实时值，界面回到打码后的空值。"""
        masked = make_metrics(pci=None, ci=None, enb_id=None, tac=None, neighbors=[])
        fake = FakeDeviceService(masked, dump=self._dump())
        service = build_service(fake)
        first = service.sample(persist=False)
        self.assertEqual(first.pci, 42)

        assert service._sticky is not None
        service._sticky = replace(service._sticky, at=service._sticky.at - 301.0)
        fake.dump = None
        fake.dump_error = "辅助 APK 返回空"
        service.apk_refresh_s = 0.0
        expired = service.sample(persist=False)

        self.assertIsNone(expired.pci)
        self.assertEqual(expired.identity_source_text, "registry")
        self.assertEqual(expired.identity_note, "")
        self.assertIsNone(service._sticky)

    def test_sticky_identity_ignored_when_registry_already_has_values(self) -> None:
        """未打码机型：registry 自己就有 PCI，不会被缓存值覆盖。"""
        fake = FakeDeviceService(make_metrics(), dump=self._dump())
        service = build_service(fake)
        service.sample(persist=False)

        fake.dump = None
        service.apk_refresh_s = 0.0
        snapshot = service.sample(persist=False)
        self.assertEqual(snapshot.pci, 100)  # registry 原值，不是 APK 的 42
        self.assertEqual(snapshot.identity_source, "registry")
        self.assertEqual(snapshot.identity_note, "")

    def test_with_apk_false_or_disabled_skips_dump(self) -> None:
        fake = FakeDeviceService(make_metrics(), dump=self._dump())
        service = build_service(fake)

        snapshot = service.sample(persist=False, with_apk=False)
        self.assertEqual(fake.dump_calls, 0)
        self.assertEqual(snapshot.apk_error, "")
        self.assertEqual(snapshot.apk_captured_at, "")
        self.assertEqual(snapshot.identity_source_text, "registry")

        fake.use_apk = False
        service.sample(persist=False)
        self.assertEqual(fake.dump_calls, 0)


if __name__ == "__main__":
    unittest.main()

