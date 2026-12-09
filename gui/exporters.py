"""结果导出：CSV（UTF-8 BOM，Excel 直接打开）与 PDF 报告（QtPrintSupport）。

导出列名在这里集中定义，页面只负责选文件与展示提示；
所有数据仍来自 ``QueryService``，GUI 不直接写 SQL。
"""

from __future__ import annotations

import csv
import html
import re
from collections.abc import Mapping as MappingABC
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QTextDocument, QTextFrame, QTextTable
from PyQt5.QtPrintSupport import QPrinter

from db.models import (
    CALL_RESULT,
    EVENT_TYPE,
    GNSS_CONSTELLATION,
    OPERATOR,
    POINT_STATUS,
    POINT_TYPE,
    PROJECT_STATUS,
    label_of,
)

# (字段名, 中文表头)
SUMMARY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("point_type", "点位类型"),
    ("location_desc", "位置描述"),
    ("remark", "备注"),
    ("test_status", "测试状态"),
    ("serving_sample_cnt", "采样数"),
    ("rsrp_avg", "RSRP均值(dBm)"),
    ("rsrp_min", "RSRP最小(dBm)"),
    ("rsrp_max", "RSRP最大(dBm)"),
    ("rsrq_avg", "RSRQ均值(dB)"),
    ("sinr_avg", "SINR均值(dB)"),
    ("dl_throughput_avg", "MAC下行吞吐(Mbps)"),
    ("ping_avg", "Ping均值(ms)"),
    ("ping_loss", "丢包率(%)"),
    ("download_speed", "下载速率(Mbps)"),
    ("upload_speed", "上传速率(Mbps)"),
    ("call_cnt", "拨测次数"),
    ("call_ok_cnt", "接通次数"),
    ("avg_call_quality", "平均MOS"),
    ("last_sample_time", "最后采样时间"),
    ("perf_test_time", "性能测试时间"),
    ("gnss_latitude", "纬度"),
    ("gnss_longitude", "经度"),
    ("gnss_used", "定位卫星数"),
    ("gnss_fix_time", "定位时间"),
)

GNSS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("location_desc", "位置描述"),
    ("remark", "备注"),
    ("sample_time", "采样时间"),
    ("provider", "定位来源"),
    ("latitude", "纬度"),
    ("longitude", "经度"),
    ("altitude", "海拔(m)"),
    ("accuracy_h", "水平精度(m)"),
    ("accuracy_v", "垂直精度(m)"),
    ("speed", "速度(m/s)"),
    ("bearing", "方位角(°)"),
    ("satellite_count", "可见卫星"),
    ("used_in_fix", "定位卫星"),
    ("max_cn0", "最强CN0(dBHz)"),
    ("mean_cn0", "平均CN0(dBHz)"),
    ("fix_time", "定位时间"),
    ("age_s", "定位时效(s)"),
    ("source", "数据源"),
)

GNSS_SATELLITE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("constellation", "星座"),
    ("svid", "卫星编号"),
    ("cn0", "载噪比(dBHz)"),
    ("elevation", "仰角(°)"),
    ("azimuth", "方位角(°)"),
    ("used_in_fix", "参与定位"),
    ("sample_time", "采样时间"),
    ("fix_time", "定位时间"),
)

SERVING_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("location_desc", "位置描述"),
    ("remark", "备注"),
    ("sample_time", "采样时间"),
    ("network_mode", "制式"),
    ("mcc", "MCC"),
    ("mnc", "MNC"),
    ("enb_id", "eNB"),
    ("ci", "CI"),
    ("pci", "PCI"),
    ("tac", "TAC"),
    ("earfcn_dl", "下行EARFCN"),
    ("band", "频段"),
    ("bandwidth", "带宽(MHz)"),
    ("rsrp", "RSRP(dBm)"),
    ("rsrq", "RSRQ(dB)"),
    ("sinr", "SINR(dB)"),
    ("rssi", "RSSI(dBm)"),
    ("tx_power", "发射功率"),
    ("ta", "TA"),
    ("mimo_rank", "MIMO Rank"),
    ("dl_modulation", "下行调制"),
    ("ul_modulation", "上行调制"),
    ("prb_count", "PRB"),
    ("mac_throughput", "MAC吞吐(Mbps)"),
    ("bler", "BLER"),
    ("sample_count", "采样次数"),
)

VOICE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("location_desc", "位置描述"),
    ("remark", "备注"),
    ("call_index", "第几次"),
    ("test_time", "测试时间"),
    ("call_duration", "通话时长(s)"),
    ("call_quality", "MOS"),
    ("call_result", "结果"),
)

PERFORMANCE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("location_desc", "位置描述"),
    ("remark", "备注"),
    ("ping_avg", "Ping均值(ms)"),
    ("ping_loss", "丢包率(%)"),
    ("download_speed", "下载速率(Mbps)"),
    ("upload_speed", "上传速率(Mbps)"),
    ("test_time", "测试时间"),
)

NEIGHBOR_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("location_desc", "位置描述"),
    ("remark", "备注"),
    ("sample_time", "采样时间"),
    ("pci", "PCI"),
    ("earfcn", "EARFCN"),
    ("band", "频段"),
    ("rsrp", "RSRP(dBm)"),
    ("rsrq", "RSRQ(dB)"),
    ("priority", "重选优先级"),
    ("is_same_freq", "同频"),
    ("is_handover_candidate", "切换候选"),
)

EVENT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_no", "工程编号"),
    ("site_name", "站点名称"),
    ("floor", "楼层"),
    ("point_name", "点位名称"),
    ("location_desc", "位置描述"),
    ("remark", "备注"),
    ("event_time", "事件时间"),
    ("event_type", "事件类型"),
    ("event_detail", "事件详情"),
    ("before_pci", "切换前PCI"),
    ("after_pci", "切换后PCI"),
    ("rsrp_before", "切换前RSRP(dBm)"),
    ("sinr_before", "切换前SINR(dB)"),
)

# 英文枚举码 -> 中文（未知码保持原样，避免静默丢数据）
_ENUM_COLUMNS: dict[str, Mapping[str, str]] = {
    "point_type": POINT_TYPE,
    "test_status": POINT_STATUS,
    "call_result": CALL_RESULT,
    "event_type": EVENT_TYPE,
    "project_status": PROJECT_STATUS,
    "constellation": GNSS_CONSTELLATION,
}

_BOOLEAN_COLUMNS: frozenset[str] = frozenset(
    {"is_same_freq", "is_handover_candidate", "used_in_fix"}
)

# 当前采集器未提供的字段：导出时明确写“未采集”，不要伪装成 0
_UNCOLLECTED_COLUMNS: frozenset[str] = frozenset(
    {
        "tx_power",
        "mimo_rank",
        "dl_modulation",
        "ul_modulation",
        "prb_count",
        "mac_throughput",
        "bler",
        "gnss_latitude",
        "gnss_longitude",
        "gnss_used",
        "latitude",
        "longitude",
    }
)

_FILENAME_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _record_get(record: Any, key: str, default: Any = None) -> Any:
    """同时兼容 Mapping 与 sqlite3.Row（Row 没有 ``.get``）。

    查询服务已统一返回 dict；这里保留兜底，防止后续 DAO 改动再次把 Row
    泄漏到导出层导致 AttributeError。
    """
    if isinstance(record, MappingABC):
        return record.get(key, default)
    try:
        return record[key]
    except (IndexError, KeyError, TypeError):
        return default


def _csv_text(record: Any, key: str) -> str:
    value = _record_get(record, key)
    if key in _UNCOLLECTED_COLUMNS and value is None:
        text = "未采集"
    elif key in _ENUM_COLUMNS:
        text = label_of(_ENUM_COLUMNS[key], value, _text(value))
    elif key in _BOOLEAN_COLUMNS:
        if value is None:
            text = ""
        else:
            try:
                text = "是" if int(value) else "否"
            except (TypeError, ValueError):
                text = _text(value)
    else:
        text = _text(value)
    # 防 CSV 公式注入：仅处理文本字段，负数/数值不受影响
    if isinstance(value, str) and text.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def rows_for_csv(
    records: Iterable[Any],
    columns: Sequence[tuple[str, str]],
) -> tuple[list[str], list[list[str]]]:
    """按列定义把数据库行转换成 CSV 表头 + 字符串行。"""
    header = [caption for _key, caption in columns]
    rows = [[_csv_text(record, key) for key, _caption in columns] for record in records]
    return header, rows


def write_csv(
    path: str | Path,
    columns: Sequence[tuple[str, str]],
    records: Iterable[Any],
) -> Path:
    """写 CSV；使用 UTF-8 BOM，避免 Windows Excel 打开中文乱码。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    header, rows = rows_for_csv(records, columns)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return target


def export_summary_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, SUMMARY_COLUMNS, records)


def export_serving_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, SERVING_COLUMNS, records)


def export_voice_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, VOICE_COLUMNS, records)


def export_performance_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, PERFORMANCE_COLUMNS, records)


def export_neighbor_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, NEIGHBOR_COLUMNS, records)


def export_event_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, EVENT_COLUMNS, records)


def export_gnss_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, GNSS_COLUMNS, records)


def export_gnss_satellite_csv(path: str | Path, records: Iterable[Any]) -> Path:
    return write_csv(path, GNSS_SATELLITE_COLUMNS, records)


def _fmt(value: Any, unit: str = "") -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, float):
        return f"{value:g}{unit}"
    return f"{value}{unit}"


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]], *, limit: int | None = None) -> str:
    body: list[str] = []
    for index, row in enumerate(rows):
        if limit is not None and index >= limit:
            break
        cells = "".join(f"<td>{html.escape(_fmt(cell))}</td>" for cell in row)
        body.append(f"<tr>{cells}</tr>")
    head = "".join(f"<th>{html.escape(str(item))}</th>" for item in headers)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def build_report_html(
    project: Mapping[str, Any],
    aggregate: Mapping[str, Any],
    points: Sequence[Any],
    voices: Sequence[Any],
    *,
    generated_at: str | None = None,
    max_points: int = 500,
    max_voices: int = 800,
    floor: str | None = None,
) -> str:
    """生成可打印的 PDF 报告 HTML（工程概况 + 指标汇总 + 点位/拨测明细）。

    ``floor`` 非空时，汇总与明细都应来自同一楼层的查询结果；报告里会
    显式标注统计范围，避免误读为全工程数据。``points``/``voices`` 允许
    是 ``sqlite3.Row`` 或普通 dict。
    """
    stats = dict(_record_get(aggregate, "points") or {})
    serving = dict(_record_get(aggregate, "serving") or {})
    performance = dict(_record_get(aggregate, "performance") or {})
    events = dict(_record_get(aggregate, "events") or {})
    total = int(stats.get("total") or 0)
    done = int(stats.get("done") or 0)
    failed = int(stats.get("failed") or 0)
    pending = int(stats.get("pending") or 0)
    call_cnt = sum(int(_record_get(row, "call_cnt") or 0) for row in points)
    call_ok = sum(int(_record_get(row, "call_ok_cnt") or 0) for row in points)
    call_drop = sum(
        max(0, int(_record_get(row, "call_cnt") or 0) - int(_record_get(row, "call_ok_cnt") or 0))
        for row in points
    )
    avg_mos_values: list[float] = []
    for row in points:
        value = _record_get(row, "avg_call_quality")
        if value is not None:
            avg_mos_values.append(float(value))
    avg_mos = sum(avg_mos_values) / len(avg_mos_values) if avg_mos_values else None
    event_text = (
        "、".join(f"{label_of(EVENT_TYPE, key, key)} {value}" for key, value in events.items())
        or "—"
    )
    generated = generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    scope_text = f"楼层 {floor}" if floor else "全工程"

    summary_rows = [
        ("工程编号", _record_get(project, "project_no")),
        ("站点名称", _record_get(project, "site_name")),
        ("运营商", label_of(OPERATOR, _record_get(project, "operator"), "未指定")),
        ("测试规范", _record_get(project, "test_spec")),
        (
            "工程状态",
            label_of(
                PROJECT_STATUS,
                _record_get(project, "status"),
                _text(_record_get(project, "status")),
            ),
        ),
        ("统计范围", scope_text),
        ("点位进度", f"{done} / {total}（失败 {failed}，待测 {pending}）"),
        (
            "RSRP 均值 / 最小",
            f"{_fmt(serving.get('rsrp_avg'), ' dBm')} / {_fmt(serving.get('rsrp_min'), ' dBm')}",
        ),
        (
            "RSRQ / SINR 均值",
            f"{_fmt(serving.get('rsrq_avg'), ' dB')} / {_fmt(serving.get('sinr_avg'), ' dB')}",
        ),
        (
            "Ping / 丢包",
            f"{_fmt(performance.get('ping_avg'), ' ms')} / {_fmt(performance.get('ping_loss_avg'), ' %')}",
        ),
        (
            "下载 / 上传均值",
            f"{_fmt(performance.get('download_avg'), ' Mbps')} / {_fmt(performance.get('upload_avg'), ' Mbps')}",
        ),
        (
            "语音拨测",
            f"共 {call_cnt} 次 / 接通 {call_ok} / 未接通或掉话 {call_drop} / 平均 MOS {_fmt(avg_mos)}",
        ),
        ("射频事件", event_text),
        ("报告生成时间", generated),
    ]

    point_rows = [
        (
            _record_get(row, "floor"),
            _record_get(row, "point_name"),
            _record_get(row, "location_desc"),
            _record_get(row, "remark"),
            label_of(
                POINT_STATUS,
                _record_get(row, "test_status"),
                _text(_record_get(row, "test_status")),
            ),
            _record_get(row, "serving_sample_cnt"),
            _record_get(row, "rsrp_avg"),
            _record_get(row, "sinr_avg"),
            _record_get(row, "ping_avg"),
            _record_get(row, "download_speed"),
            _record_get(row, "avg_call_quality"),
        )
        for row in points
    ]
    voice_rows = [
        (
            _record_get(row, "floor"),
            _record_get(row, "point_name"),
            _record_get(row, "call_index"),
            _record_get(row, "call_duration"),
            _record_get(row, "call_quality"),
            label_of(
                CALL_RESULT,
                _record_get(row, "call_result"),
                _text(_record_get(row, "call_result")),
            ),
        )
        for row in voices
    ]
    point_limit_note = (
        f"<p class='hint'>点位表仅显示前 {max_points} 行，共 {len(points)} 个点位；完整数据请导出 CSV。</p>"
        if len(points) > max_points
        else ""
    )
    voice_limit_note = (
        f"<p class='hint'>拨测表仅显示前 {max_voices} 行，共 {len(voices)} 条记录；完整数据请导出 CSV。</p>"
        if len(voices) > max_voices
        else ""
    )
    summary_table = _table(["项目", "内容"], summary_rows)
    point_table = _table(
        [
            "楼层",
            "点位",
            "位置",
            "备注",
            "状态",
            "采样",
            "RSRP均值",
            "SINR均值",
            "Ping",
            "下载Mbps",
            "MOS",
        ],
        point_rows,
        limit=max_points,
    )
    voice_table = _table(
        ["楼层", "点位", "序号", "通话(s)", "MOS", "结果"], voice_rows, limit=max_voices
    )
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
body {{ font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; color:#1f2937; font-size:10pt; }}
h1 {{ font-size:18pt; color:#0f172a; margin:0 0 4px 0; }}
h2 {{ font-size:12pt; color:#1d4ed8; margin:16px 0 6px 0; border-bottom:1px solid #dbeafe; padding-bottom:3px; }}
p.hint {{ color:#6b7280; font-size:8.5pt; margin:2px 0 6px 0; }}
table {{ width:100%; border-collapse:collapse; margin:4px 0 8px 0; }}
th {{ background:#eff6ff; color:#1e3a8a; text-align:left; font-size:9pt; }}
th, td {{ border:1px solid #d1d5db; padding:3px 5px; vertical-align:top; }}
tr:nth-child(even) td {{ background:#f8fafc; }}
</style></head><body>
<h1>4G 室内分布工程测试报告</h1>
<p class="hint">数据来源：survey_data.db；统计范围：{html.escape(scope_text)}；本报告由 4G 勘测助手自动生成。</p>
<h2>工程概况与汇总</h2>
{summary_table}
<h2>点位测试结果</h2>
{point_limit_note}
{point_table}
<h2>语音拨测明细</h2>
{voice_limit_note}
{voice_table}
</body></html>"""


def _repeat_table_headers(frame: QTextFrame) -> None:
    """让跨页表格在每页重复表头。

    QTextDocument 不会像浏览器那样自动重复 ``<thead>``；对至少三列的数据
    表设置 ``headerRowCount=1`` 后，Qt 自己会在分页处补表头。两列的键值表
    和 KPI 表不设置，避免把普通首行误当表头。
    """
    for child in frame.childFrames():
        if isinstance(child, QTextTable):
            if child.rows() > 1 and child.columns() >= 3:
                table_format = child.format()
                if table_format.headerRowCount() != 1:
                    table_format.setHeaderRowCount(1)
                    child.setFormat(table_format)
        _repeat_table_headers(child)


def write_pdf_report(
    path: str | Path,
    html_text: str,
    resources: Mapping[str, Any] | None = None,
) -> Path:
    """用 QtPrintSupport 输出 A4 横向 PDF（不依赖额外第三方库）。

    ``resources`` 是报告层返回的 ``{资源键: QImage}`` 映射；HTML 里的
    ``<img src="键">`` 必须先在 QTextDocument 注册，否则 Qt 只画占位框。

    打印接口在目标不可写/驱动失败时不一定抛异常，可能只留下空文件；
    这里显式校验产物，避免界面提示“导出成功”但用户找不到文件。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    printer = QPrinter(QPrinter.HighResolution)
    printer.setOutputFormat(QPrinter.PdfFormat)
    printer.setOutputFileName(str(target))
    printer.setPageSize(QPrinter.A4)
    printer.setOrientation(QPrinter.Landscape)
    printer.setPageMargins(10.0, 10.0, 10.0, 10.0, QPrinter.Millimeter)
    document = QTextDocument()
    for key, image in (resources or {}).items():
        document.addResource(QTextDocument.ImageResource, QUrl(str(key)), image)
    document.setHtml(html_text)
    _repeat_table_headers(document.rootFrame())
    document.print_(printer)
    if not target.exists() or target.stat().st_size == 0:
        raise OSError(f"PDF 未生成或文件为空：{target}")
    return target


def safe_filename_component(value: Any, fallback: str = "未命名", max_length: int = 80) -> str:
    """把工程编号等用户输入转成 Windows 合法文件名片段。"""
    text = _text(value).strip()
    text = _FILENAME_BAD_CHARS.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        return fallback
    if text.upper() in _WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    if len(text) > max_length:
        text = text[:max_length].rstrip(" .")
    return text or fallback


def timestamp_name(prefix: str, suffix: str) -> str:
    """生成带时间戳的默认文件名（不含路径，且对 Windows 非法字符安全）。"""
    safe_prefix = safe_filename_component(prefix, "导出")
    safe_suffix = re.sub(r"[^0-9A-Za-z]+", "", _text(suffix)).lower() or "dat"
    return f"{safe_prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{safe_suffix}"
