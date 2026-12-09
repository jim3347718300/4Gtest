"""厂商差异表：把"机型相关"的东西集中成数据，解析器里不写 if-else。

现实约束（2026-12 实测）：
* Android 13+（SDK 33+）的 CellIdentity.toString() 会把 PCI/CI/TAC/EARFCN 打成 [****]，
  与是否 root 无关；因此 vivo V2309A（Android 17 / SDK 37）只能拿到信号与频段，
  拿不到小区标识。解析器统一返回 None，并在 raw_json.missing 里标注，绝不写 0 冒充。
* 华为 EMUI 的 dumpsys telephony.registry 可能没有 mCellSignalStrengthLte 段，
  需要回退到 mSignalStrength 的位置参数；
* vivo/OPPO 的 gsm.network.type 形如 "LTE,LTE"（双卡），取第一个有效值；
* 邻区（mCellInfo 中 mRegistered=NO）在打码机型上只有电平没有标识，无法入 t_lte_neighbor_cell
  （该表 pci NOT NULL），采集器会把邻区电平序列写进服务小区 raw_json。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VendorProfile:
    """一个厂商系列的采集口径。"""

    key: str
    label: str
    aliases: tuple[str, ...]
    signal_sources: tuple[str, ...] = ("mLte", "mCellInfo")
    network_type_props: tuple[str, ...] = ("gsm.network.type",)
    supports_vivo_fields: bool = False
    notes: str = ""

    @property
    def registry_has_lte_block(self) -> bool:
        return "mLte" in self.signal_sources


VIVO = VendorProfile(
    key="vivo",
    label="vivo / iQOO（OriginOS）",
    aliases=("vivo", "iqoo", "bbk"),
    signal_sources=("mLte", "mCellInfo", "mVivoTelephonyDisplayInfo"),
    supports_vivo_fields=True,
    notes="双卡时 gsm.network.type 为 'LTE,LTE'；mCellInfo 含 1 个主小区 + 若干邻区电平",
)

HUAWEI = VendorProfile(
    key="huawei",
    label="华为 / 荣耀（EMUI / HarmonyOS）",
    aliases=("huawei", "honor", "hwd"),
    signal_sources=("mLte", "mSignalStrength"),
    notes="部分 EMUI 版本 registry 缺 mLte 段，回退 mSignalStrength 位置参数",
)

XIAOMI = VendorProfile(
    key="xiaomi",
    label="小米 / Redmi / POCO（MIUI / HyperOS）",
    aliases=("xiaomi", "redmi", "poco", "mi"),
    signal_sources=("mLte", "mCellInfo"),
    notes="MIUI 的 dumpsys 输出字段与 AOSP 一致，无需特殊处理",
)

OPPO = VendorProfile(
    key="oppo",
    label="OPPO / realme / 一加（ColorOS）",
    aliases=("oppo", "realme", "oneplus", "oplus"),
    signal_sources=("mLte", "mCellInfo"),
    notes="ColorOS 的 NetworkAgentInfo 文本较长，解析只取首行关键字段",
)

GENERIC = VendorProfile(
    key="generic",
    label="通用 Android（AOSP 口径）",
    aliases=(),
    notes="未知厂商按 AOSP dumpsys 文本解析，字段缺失时自动降级",
)

PROFILES: tuple[VendorProfile, ...] = (VIVO, HUAWEI, XIAOMI, OPPO, GENERIC)


def detect_vendor(manufacturer: str = "", brand: str = "", model: str = "") -> str:
    """按 厂商 / 品牌 / 型号 关键字识别厂商代码。"""
    text = " ".join(part for part in (manufacturer, brand, model) if part).lower()
    for profile in PROFILES:
        if profile.key == "generic":
            continue
        if any(alias in text for alias in profile.aliases):
            return profile.key
    return GENERIC.key


def profile_for(manufacturer: str = "", brand: str = "", model: str = "") -> VendorProfile:
    key = detect_vendor(manufacturer, brand, model)
    return next((p for p in PROFILES if p.key == key), GENERIC)


def identity_expected(sdk: int) -> bool:
    """SDK < 33 的机器才有可能在 dumpsys 文本里看到真实 PCI/CI。"""
    return bool(sdk) and int(sdk) < 33


def capability_report(profile: VendorProfile, sdk: int, *, apk_ready: bool | None = None) -> dict[str, object]:
    """给 CLI 打印的能力矩阵（也是写进 raw_json 的采集口径说明）。

    apk_ready=True 表示辅助 APK 已安装且授权，PCI/CI 可从 getAllCellInfo 取到；
    为 None 表示未检测（能力矩阵只反映 dumpsys 口径）。
    """
    registry_identity = identity_expected(sdk)
    identity = registry_identity or bool(apk_ready)
    if registry_identity:
        source: str | None = "registry"
    elif apk_ready:
        source = "apk"
    else:
        source = None
    return {
        "vendor": profile.key,
        "vendor_label": profile.label,
        "sdk": int(sdk),
        "identity_expected": identity,
        "identity_source": source,
        "apk_ready": apk_ready,
        "neighbors_expected": identity,
        "signal_fields": ["rsrp", "rsrq", "sinr", "rssi", "level"],
        "notes": profile.notes,
        "missing_hint": [] if identity else ["pci", "ci", "enb_id", "tac", "neighbors"],
    }
