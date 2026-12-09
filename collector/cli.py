"""采集器命令行入口。

用法（在软件目录下执行）：
    python -m collector.cli devices                  列出 adb 设备
    python -m collector.cli info                     设备档案 + 本机采集能力
    python -m collector.cli pair                      USB 切 WiFi（只需执行一次）
    python -m collector.cli connect [--host IP]       重新连上 WiFi 设备
    python -m collector.cli probe [--out DIR]         落盘原始报文（标定 / 排障）
    python -m collector.cli apk                       查看辅助 APK（PCI/CI 通道）状态
    python -m collector.cli apk --install [APK]       安装辅助 APK（默认自动找 apk/*.apk）
    python -m collector.cli apk --dump [FILE]         触发一次 getAllCellInfo 并输出 JSON
    python -m collector.cli apk --grant               重新授予定位 / 电话权限
    python -m collector.cli apk --uninstall           卸载辅助 APK
    python -m collector.cli parse --file dump.txt     离线解析一份注册表文本
    python -m collector.cli collect --point 12 --count 10 --interval 500
    python -m collector.cli collect --project 1 --limit 5
    python -m collector.cli continuous --interval 1000
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from pathlib import Path
from typing import Any, Sequence

from collector.adb_client import AdbClient
from collector.collect_service import CollectService, summarize_events
from collector.config import CollectorConfig
from collector.errors import CollectorError
from collector.log_setup import setup_logging as _setup_logging
from collector.parsers.registry import parse_registry
from collector.merge import extract_metrics, missing_fields
from collector.probe import probe
from db.database import DatabaseManager

logger = logging.getLogger("collector.cli")


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m collector.cli",
        description="4G 射频采集器（免 root，adb 免驱）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    parser.add_argument("--no-apk", action="store_true", help="不使用辅助 APK（纯 dumpsys 口径）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("devices", help="列出 adb 设备")
    sub.add_parser("info", help="打印设备档案与采集能力")
    sub.add_parser("capabilities", help="只打印采集能力矩阵（JSON）")

    pair = sub.add_parser("pair", help="USB 切 WiFi：adb tcpip + adb connect")
    pair.add_argument("--port", type=int, default=5555, help="adbd TCP 端口，默认 5555")

    connect = sub.add_parser("connect", help="重新连接 WiFi 设备（mDNS 或指定 IP）")
    connect.add_argument("--host", help="上次已知的 IP，可省略（默认走 mDNS / wlan0）")
    connect.add_argument("--port", type=int, default=5555)

    probe = sub.add_parser("probe", help="落盘原始 dumpsys / getprop 文本")
    probe.add_argument("--out", help="输出目录，默认 logs/probe_bootstrap")

    apk = sub.add_parser("apk", help="辅助 APK（getAllCellInfo，绕过 toString 打码）")
    apk.add_argument(
        "--install",
        nargs="?",
        const="",
        metavar="APK",
        help="安装 APK（省略路径时自动找 apk/ 目录下的 apk 文件）",
    )
    apk.add_argument("--dump", nargs="?", const="", metavar="FILE", help="触发一次 dump；FILE 为空则打印 JSON")
    apk.add_argument("--grant", action="store_true", help="重新授予定位与电话权限")
    apk.add_argument(
        "--live-status",
        action="store_true",
        help="只读查看手机端持续定位/悬浮窗状态（不会启动或停止服务）",
    )
    apk.add_argument("--uninstall", action="store_true", help="卸载辅助 APK")
    apk.add_argument("--serial", help="指定设备序列号（多设备同时连接时必填）")

    parse_cmd = sub.add_parser("parse", help="离线解析 dumpsys telephony.registry 文本")
    parse_cmd.add_argument("--file", required=True, help="注册表文本路径（UTF-8）")
    parse_cmd.add_argument("--json", action="store_true", help="输出完整 JSON")

    collect = sub.add_parser("collect", help="采集采样点并写入 survey_data.db")
    target = collect.add_mutually_exclusive_group(required=True)
    target.add_argument("--point", type=int, help="采样点 ID")
    target.add_argument("--project", type=int, help="按工程批量采集（断点续测）")
    collect.add_argument("--count", type=int, help="每个点位的采样次数，默认取配置 10")
    collect.add_argument("--interval", type=int, dest="interval", help="采样间隔 ms，默认 1000")
    collect.add_argument("--append", action="store_true", help="保留该点历史数据（默认覆盖）")
    collect.add_argument("--limit", type=int, help="批量模式最多采几个点位")
    collect.add_argument("--stop-on-error", action="store_true", help="批量模式遇到失败立即停止")
    collect.add_argument("--serial", help="指定设备序列号（USB 与 WiFi 可能不同）")
    collect.add_argument("--db", help="数据库路径，默认 survey_data.db")
    collect.add_argument("--quiet", action="store_true", help="不打印逐次采样进度")

    continuous = sub.add_parser("continuous", help="实时监测（不写数据库）")
    continuous.add_argument("--count", type=int, default=0, help="采样次数，0 表示一直采")
    continuous.add_argument("--interval", type=int, dest="interval", help="采样间隔 ms")
    continuous.add_argument("--serial", help="指定设备序列号")
    continuous.add_argument("--quiet", action="store_true")
    return parser


def config_from_args(args: argparse.Namespace) -> CollectorConfig:
    overrides: dict[str, Any] = {}
    if getattr(args, "serial", None):
        overrides["serial"] = args.serial
    if getattr(args, "interval", None):
        overrides["interval_ms"] = args.interval
    if getattr(args, "count", None):
        overrides["sample_count"] = args.count
    if getattr(args, "port", None):
        overrides["tcpip_port"] = args.port
    if getattr(args, "db", None):
        overrides["db_path"] = Path(args.db)
    if getattr(args, "no_apk", False):
        overrides["use_apk"] = False
    return CollectorConfig.from_env(**overrides)


def setup_logging(verbose: bool, log_dir: Path) -> Path | None:
    """控制台 + ``logs/collector.log``（滚动、UTF-8）；返回实际日志文件路径。"""
    return _setup_logging(verbose=verbose, log_dir=log_dir, filename="collector.log")



# ---------------------------------------------------------------------------
# 子命令实现
# ---------------------------------------------------------------------------
def cmd_devices(config: CollectorConfig) -> int:
    from collector.device import list_devices

    client = AdbClient.from_config(config)
    print(client.version())
    entries = list_devices(client)
    if not entries:
        print("未发现设备：请插好数据线，并在手机上允许 USB 调试", file=sys.stderr)
        return 1
    for entry in entries:
        print(entry.describe())
    return 0


def cmd_info(config: CollectorConfig) -> int:
    from collector.apk_probe import ApkProbe
    from collector.device import DeviceInspector
    from collector.vendor_profiles import capability_report, profile_for

    client = AdbClient.from_config(config)
    serial = client.require_device()
    info = DeviceInspector(client).info(serial)
    profile = profile_for(info.manufacturer, info.brand, info.model)
    apk_status = ApkProbe(client, timeout_s=max(10.0, config.shell_timeout_s)).status()
    caps = capability_report(profile, info.sdk, apk_ready=apk_status.ready)
    print(f"设备：{info.label}（{info.serial}）")
    print(f"厂商口径：{profile.label}")
    print(f"Android：{info.android_release}（SDK {info.sdk}）  基带：{info.baseband or '未知'}")
    print(f"SIM 运营商：{info.sim_operator_numeric or '未知'}  制式：{info.network_type or '未知'}")
    print(apk_status.describe())
    source = caps["identity_source"] or "无"
    print(f"PCI/CI 可采：{'是' if caps['identity_expected'] else '否'}（来源：{source}）")
    if caps["missing_hint"]:
        print("预计缺失：" + "、".join(caps["missing_hint"]))
    print(f"说明：{profile.notes}")
    return 0


def cmd_capabilities(config: CollectorConfig) -> int:
    from collector.apk_probe import ApkProbe
    from collector.device import DeviceInspector
    from collector.vendor_profiles import capability_report, profile_for

    client = AdbClient.from_config(config)
    serial = client.require_device()
    info = DeviceInspector(client).info(serial)
    profile = profile_for(info.manufacturer, info.brand, info.model)
    apk_status = ApkProbe(client, timeout_s=max(10.0, config.shell_timeout_s)).status()
    report = capability_report(profile, info.sdk, apk_ready=apk_status.ready)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_apk(config: CollectorConfig, args: argparse.Namespace) -> int:
    from collector.apk_probe import ApkProbe, find_local_apk

    if not config.use_apk:
        print("已通过 --no-apk / FG_USE_APK=0 关闭辅助 APK", file=sys.stderr)
        return 1
    client = AdbClient.from_config(config)
    probe = ApkProbe(client, timeout_s=max(10.0, config.shell_timeout_s))
    if getattr(args, "uninstall", False):
        print(probe.uninstall())
        print(probe.status(refresh=True).describe())
        return 0
    if getattr(args, "install", None) is not None:
        target = Path(args.install) if args.install else find_local_apk()
        if target is None:
            print(f"未找到 APK：请把 apk 文件放到 {config.local_apk_dir} 或显式指定路径", file=sys.stderr)
            return 1
        print(probe.install(target))
        print(probe.status(refresh=True).describe())
        return 0
    if getattr(args, "live_status", False):
        status = probe.status(refresh=True)
        print(f"手机端持续定位：{'运行中' if status.live_running else '未开启'}")
        if status.overlay_allowed is None:
            print("悬浮窗权限：未知（可读不到 appops）")
        else:
            print(f"悬浮窗权限：{'已授权' if status.overlay_allowed else '未授权'}")
        print(status.describe())
        print("提示：启停只能在手机「4G探针」页操作；PC 不代启动、不修改 appops。")
        return 0 if status.installed else 1
    if getattr(args, "grant", False):
        for name, granted in probe.grant().items():
            print(f"{'OK  ' if granted else 'FAIL'} {name}")
        print(probe.status(refresh=True).describe())
        return 0
    if getattr(args, "dump", None) is not None:
        if args.dump:
            saved = probe.dump_to_file(Path(args.dump))
            print(f"原始 JSON 已保存：{saved}")
            return 0
        dump, error = probe.read_dump()
        if dump is None:
            print(error or "辅助 APK 无输出", file=sys.stderr)
            return 1
        print(json.dumps(dump.as_dict(), ensure_ascii=False, indent=2))
        cell = dump.serving_cell()
        if cell is not None:
            print(
                f"主小区：PCI={cell.pci} CI={cell.ci} TAC={cell.tac} EARFCN={cell.earfcn}"
                f" band={cell.band} RSRP={cell.rsrp} SINR={cell.sinr}"
            )
        return 0 if dump.ok else 1
    print(probe.status().describe())
    return 0


def cmd_pair(config: CollectorConfig) -> int:
    from collector.device import WirelessConnector

    client = AdbClient.from_config(config)
    endpoint = WirelessConnector(client, config.tcpip_port).enable()
    print(f"已切换 WiFi：{endpoint.describe()}")
    print(f"后续命令可加 --serial {endpoint.serial}，或直接拔掉数据线（mDNS 会自动发现）")
    return 0


def cmd_connect(config: CollectorConfig, host: str | None) -> int:
    from collector.device import WirelessConnector

    client = AdbClient.from_config(config)
    connector = WirelessConnector(client, config.tcpip_port)
    endpoint = connector.resolve(preferred_host=host)
    if endpoint is None:
        print("未找到 WiFi 端点：请先用 USB 执行 pair", file=sys.stderr)
        return 1
    print(connector.connect(endpoint) or f"adb connect {endpoint.serial}")
    return 0 if client.with_serial(endpoint.serial).has_device() else 1


def cmd_probe(config: CollectorConfig, out_dir: str | None) -> int:
    client = AdbClient.from_config(config)
    target = Path(out_dir) if out_dir else config.probe_dir
    saved = probe(client, target)
    for name, path in saved.items():
        print(f"{name:24s} -> {path}")
    print(f"共 {len(saved)} 份原始报文，目录：{target}")
    return 0


def cmd_parse(config: CollectorConfig, file_path: str, as_json: bool) -> int:
    path = Path(file_path)
    if not path.is_file():
        print(f"文件不存在：{path}", file=sys.stderr)
        return 1
    text = path.read_text(encoding="utf-8", errors="replace")
    snapshot = parse_registry(text)
    if as_json:
        print(json.dumps(snapshot.as_dict(), ensure_ascii=False, indent=2))
        return 0
    print(f"Phone Id 数：{len(snapshot.phones)}  历史通知：{len(snapshot.history)}  文本长度：{snapshot.raw_chars}")
    phone = snapshot.serving_phone()
    for item in snapshot.phones:
        flag = " <== 主卡" if phone is not None and item.phone_id == phone.phone_id else ""
        identity = item.best_identity
        print(
            f"Phone {item.phone_id}: {item.service.data_rat}/{item.service.data_reg_state}"
            f"  earfcn={item.earfcn} band={item.band} bw={item.service.bandwidth_mhz}"
            f"  pci={identity.pci if identity else None} ci={identity.ci if identity else None}"
            f"  rsrp={item.signal.rsrp} rsrq={item.signal.rsrq} sinr={item.signal.sinr}"
            f"  cells={len(item.cells)}{flag}"
        )
    if phone is None:
        print("没有可用主卡（全部未驻网）", file=sys.stderr)
        return 1
    metrics = extract_metrics(snapshot)
    if metrics is None:
        print("无法提炼指标", file=sys.stderr)
        return 1
    print(
        f"主卡指标：rsrp={metrics.rsrp} rsrq={metrics.rsrq} sinr={metrics.sinr}"
        f" band={metrics.band} earfcn={metrics.earfcn} mcc={metrics.mcc} mnc={metrics.mnc}"
    )
    print("未采集字段：" + "、".join(missing_fields([metrics])))
    return 0


def cmd_collect(config: CollectorConfig, args: argparse.Namespace) -> int:
    db = DatabaseManager(config.db_path).init()
    try:
        service = CollectService(db, config)
        on_progress = None if args.quiet else (lambda progress: print(progress.line(), flush=True))
        if args.project:
            outcomes = service.collect_project(
                int(args.project),
                count=args.count,
                interval_ms=args.interval,
                replace=not args.append,
                limit=args.limit,
                continue_on_error=not args.stop_on_error,
                on_progress=on_progress,
            )
        else:
            outcomes = [
                service.collect_point(
                    int(args.point),
                    count=args.count,
                    interval_ms=args.interval,
                    replace=not args.append,
                    on_progress=on_progress,
                )
            ]
        if not outcomes:
            print("没有待测点位（可能全部已完成），可查看 project 进度")
            return 0
        for outcome in outcomes:
            print()
            print(outcome.summary())
            for line in summarize_events(outcome.events):
                print(f"  事件：{line}")
        print(f"\n数据库：{config.db_path}")
        return 0
    finally:
        db.close_all()


def cmd_continuous(config: CollectorConfig, args: argparse.Namespace) -> int:
    db = DatabaseManager(config.db_path)  # 实时监测不写库，不执行 init
    service = CollectService(db, config)
    stop_event = threading.Event()
    on_progress = None if args.quiet else (lambda progress: print(progress.line(), flush=True))
    try:
        metrics = service.continuous(
            count=int(args.count or 0),
            interval_ms=args.interval,
            on_progress=on_progress,
            stop_event=stop_event,
        )
    except KeyboardInterrupt:
        stop_event.set()
        print("\n已停止实时监测", file=sys.stderr)
        return 130
    print(f"共采集 {len(metrics)} 个样本（未写数据库）")
    return 0


def _dispatch(args: argparse.Namespace, config: CollectorConfig) -> int:
    if args.command == "devices":
        return cmd_devices(config)
    if args.command == "info":
        return cmd_info(config)
    if args.command == "capabilities":
        return cmd_capabilities(config)
    if args.command == "pair":
        return cmd_pair(config)
    if args.command == "connect":
        return cmd_connect(config, getattr(args, "host", None))
    if args.command == "probe":
        return cmd_probe(config, getattr(args, "out", None))
    if args.command == "apk":
        return cmd_apk(config, args)
    if args.command == "parse":
        return cmd_parse(config, args.file, args.json)
    if args.command == "collect":
        return cmd_collect(config, args)
    if args.command == "continuous":
        return cmd_continuous(config, args)
    raise CollectorError(f"未知子命令：{args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = config_from_args(args)
    log_file = setup_logging(bool(getattr(args, "verbose", False)), config.log_dir)
    try:
        code = _dispatch(args, config)
    except CollectorError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        logger.error("命令失败：%s", exc)
        return 2
    except KeyboardInterrupt:
        print("已中止（Ctrl+C）", file=sys.stderr)
        return 130
    if args.verbose and log_file is not None:
        print(f"日志：{log_file}", file=sys.stderr)
    return code


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())

