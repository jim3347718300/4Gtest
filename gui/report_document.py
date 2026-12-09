"""详细 PDF 报告文档生成：概况、逐点详情、统计图表与热力图。

本模块只做“数据 -> HTML + QImage 资源”的拼装，不访问数据库；调用方
（``gui.export_center``）负责从 ``QueryService`` 取数，并在最后调用
``gui.exporters.write_pdf_report`` 打印。这样：

    * 详细报告可以脱离 GUI 单测，直接检查章节、表格和图表资源；
    * 热力图由调用方生成 QImage 后传入，避免报告层依赖地图服务；
    * 资源键只在本模块内生成，调用方按 ``DetailedReport.resources`` 注册即可。
"""

from __future__ import annotations

import html
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QImage, QPainter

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
from gui.report_charts import (
    ReportChartSeries,
    render_bar_chart,
    render_histogram,
    render_line_chart,
    render_pie_chart,
)


@dataclass(frozen=True)
class HeatmapReportPage:
    """报告末尾的一页热力图；图片与图例都由调用方预先渲染。"""

    title: str
    image: QImage
    subtitle: str = ""
    legend: QImage | None = None
    metadata: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class DetailedReport:
    html: str
    resources: Mapping[str, QImage] = field(default_factory=dict)


def _get(record: Any, key: str, default: Any = None) -> Any:
    """兼容 dict / sqlite3.Row 的取值函数。"""
    if record is None:
        return default
    if isinstance(record, Mapping):
        return record.get(key, default)
    try:
        return record[key]
    except (IndexError, KeyError, TypeError):
        return default


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _values(rows: Iterable[Any], key: str) -> list[float]:
    result: list[float] = []
    for row in rows:
        number = _num(_get(row, key))
        if number is not None:
            result.append(number)
    return result


def _avg(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _quantile(values: Sequence[float], ratio: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = max(0.0, min(1.0, float(ratio))) * (len(ordered) - 1)
    low = int(math.floor(position))
    high = int(math.ceil(position))
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _fmt(value: Any, unit: str = "", digits: int = 1) -> str:
    number = _num(value)
    if number is None:
        return "—"
    if abs(number) >= 1000 and float(number).is_integer():
        return f"{number:,.0f}{unit}"
    text = f"{number:.{digits}f}".rstrip("0").rstrip(".")
    return f"{text}{unit}"


def _fmt_int(value: Any, unit: str = "") -> str:
    number = _num(value)
    return f"{int(round(number))}{unit}" if number is not None else "—"


def _pct(part: Any, total: Any, digits: int = 1) -> str:
    numerator = _num(part) or 0.0
    denominator = _num(total) or 0.0
    if denominator <= 0:
        return "—"
    return f"{numerator / denominator * 100:.{digits}f}%"


def _esc(value: Any) -> str:
    return html.escape(_text(value), quote=True)


def _label(mapping: Mapping[str, str], value: Any, default: str = "—") -> str:
    if value is None or value == "":
        return default
    return label_of(mapping, value, _text(value))


def _bool_text(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return "是" if int(value) else "否"
    except (TypeError, ValueError):
        return _text(value)


def _table(
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    limit: int | None = None,
    classes: str = "",
    empty_text: str = "暂无数据",
) -> str:
    body: list[str] = []
    for index, row in enumerate(rows):
        if limit is not None and index >= limit:
            break
        cells = "".join(f"<td>{_esc(cell)}</td>" for cell in row)
        body.append(f"<tr>{cells}</tr>")
    if not body:
        return f"<p class='empty'>{_esc(empty_text)}</p>"
    head = "".join(f"<th>{_esc(item)}</th>" for item in headers)
    css = f" class='{classes}'" if classes else ""
    return (
        f"<table{css}><thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table>"
    )


def _kv_table(rows: Sequence[tuple[Any, Any]]) -> str:
    body = "".join(
        f"<tr><th>{_esc(key)}</th><td>{_esc(value)}</td></tr>" for key, value in rows
    )
    return f"<table class='kv'>{body}</table>"


def _kpi_cells(items: Sequence[tuple[str, Any, str]]) -> str:
    """items = (标题, 值, 补充说明)；四列栅格，适合封面/单点摘要。"""
    padded = list(items)
    while len(padded) % 4:
        padded.append(("", "", ""))
    cells = "".join(
        f"<td><div class='kpi-label'>{_esc(label)}</div>"
        f"<div class='kpi-value'>{_esc(value)}</div>"
        f"<div class='kpi-note'>{_esc(note)}</div></td>"
        for label, value, note in padded
    )
    return f"<table class='kpi'><tr>{cells}</tr></table>"


def _image(key: str, width: int) -> str:
    return (
        f"<p class='figure'><img class='chart' src='{_esc(key)}' "
        f"width='{int(width)}'></p>"
    )


def _add_image(resources: dict[str, QImage], key: str, image: QImage | None) -> bool:
    if image is None or image.isNull():
        return False
    resources[key] = image
    return True


def _pair_resources(
    resources: dict[str, QImage],
    left_key: str,
    right_key: str,
    *,
    gap: int = 16,
    display_width: int = 760,
) -> str | None:
    """把两张图横向拼成一张，避免 QTextDocument 在分页时拆散左右单元格。"""
    left = resources.get(left_key)
    right = resources.get(right_key)
    if left is None or right is None:
        return None
    height = max(left.height(), right.height())
    canvas = QImage(
        left.width() + gap + right.width(),
        height,
        QImage.Format_ARGB32_Premultiplied,
    )
    canvas.fill(QColor("#ffffff"))
    painter = QPainter(canvas)
    try:
        painter.drawImage(0, (height - left.height()) // 2, left)
        painter.drawImage(
            left.width() + gap,
            (height - right.height()) // 2,
            right,
        )
    finally:
        painter.end()
    if canvas.width() > display_width:
        canvas = canvas.scaledToWidth(display_width, Qt.SmoothTransformation)
    key = f"{left_key}__{right_key}"
    resources[key] = canvas
    return key


def _stack_images(
    top: QImage,
    bottom: QImage,
    *,
    width: int = 420,
    gap: int = 12,
    max_height: int = 520,
) -> QImage:
    """把图例纵向拼到热力图下方，避免图例被分页拆到下一页。"""
    canvas = QImage(
        max(top.width(), bottom.width()),
        top.height() + gap + bottom.height(),
        QImage.Format_ARGB32_Premultiplied,
    )
    canvas.fill(QColor("#ffffff"))
    painter = QPainter(canvas)
    try:
        painter.drawImage(0, 0, top)
        painter.drawImage(
            max(0, (canvas.width() - bottom.width()) // 2),
            top.height() + gap,
            bottom,
        )
    finally:
        painter.end()
    if canvas.width() != width or canvas.height() > max_height:
        canvas = canvas.scaled(
            width,
            max_height,
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
    return canvas

    grouped: dict[int, list[Any]] = defaultdict(list)
    for row in rows:
        try:
            point_id = int(_get(row, "point_id"))
        except (TypeError, ValueError):
            continue
        grouped[point_id].append(row)
    return grouped


def _group_by_point(rows: Iterable[Any]) -> dict[int, list[Any]]:
    grouped: dict[int, list[Any]] = defaultdict(list)
    for row in rows:
        try:
            point_id = int(_get(row, "point_id"))
        except (TypeError, ValueError):
            continue
        grouped[point_id].append(row)
    return grouped


def _sorted_rows(rows: Iterable[Any], key: str, *, reverse: bool = False) -> list[Any]:
    def sort_key(row: Any) -> tuple[int, str]:
        value = _get(row, key)
        return (1, "") if value is None else (0, _text(value))

    return sorted(rows, key=sort_key, reverse=reverse)


def _voice_stats(rows: Sequence[Any]) -> dict[str, Any]:
    calls = len(rows)
    connected = sum(1 for row in rows if _text(_get(row, "call_result")) == "connected")
    dropped = sum(1 for row in rows if _text(_get(row, "call_result")) == "dropped")
    quality = _values(rows, "call_quality")
    duration = _values(rows, "call_duration")
    return {
        "calls": calls,
        "connected": connected,
        "dropped": dropped,
        "other": max(0, calls - connected - dropped),
        "avg_mos": _avg(quality),
        "duration": sum(duration) if duration else None,
    }


def _latest_gnss(rows: Sequence[Any]) -> Any | None:
    if not rows:
        return None

    def key(row: Any) -> tuple[int, str]:
        try:
            gnss_id = int(_get(row, "gnss_id") or 0)
        except (TypeError, ValueError):
            gnss_id = 0
        return (gnss_id, _text(_get(row, "fix_time") or _get(row, "sample_time")))

    return max(rows, key=key)


def _cell_groups(rows: Sequence[Any]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str, str, str], list[Any]] = defaultdict(list)
    for row in rows:
        key = (
            _text(_get(row, "pci")),
            _text(_get(row, "ci")),
            _text(_get(row, "enb_id")),
            _text(_get(row, "earfcn_dl")),
            _text(_get(row, "band")),
        )
        grouped[key].append(row)
    result: list[dict[str, Any]] = []
    for (pci, ci, enb, earfcn, band), items in grouped.items():
        values = _values(items, "rsrp")
        point_ids = {
            int(_get(item, "point_id"))
            for item in items
            if _num(_get(item, "point_id")) is not None
        }
        result.append(
            {
                "pci": pci,
                "ci": ci,
                "enb": enb,
                "earfcn": earfcn,
                "band": band,
                "count": len(items),
                "points": len(point_ids),
                "rsrp_avg": _avg(values),
                "rsrp_min": min(values) if values else None,
                "rsrp_max": max(values) if values else None,
                "sinr_avg": _avg(_values(items, "sinr")),
                "throughput_avg": _avg(_values(items, "mac_throughput")),
            }
        )
    return sorted(result, key=lambda item: (-int(item["count"]), item["pci"]))


def _neighbor_groups(rows: Sequence[Any]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[Any]] = defaultdict(list)
    for row in rows:
        key = (
            _text(_get(row, "pci")),
            _text(_get(row, "earfcn")),
            _text(_get(row, "band")),
        )
        grouped[key].append(row)
    result: list[dict[str, Any]] = []
    for (pci, earfcn, band), items in grouped.items():
        values = _values(items, "rsrp")
        result.append(
            {
                "pci": pci,
                "earfcn": earfcn,
                "band": band,
                "count": len(items),
                "rsrp_avg": _avg(values),
                "rsrp_max": max(values) if values else None,
                "same_freq": sum(
                    1 for row in items if _num(_get(row, "is_same_freq")) == 1
                ),
                "handover": sum(
                    1
                    for row in items
                    if _num(_get(row, "is_handover_candidate")) == 1
                ),
            }
        )
    return sorted(
        result,
        key=lambda item: (
            item["rsrp_avg"] is None,
            -(item["rsrp_avg"] if item["rsrp_avg"] is not None else -999.0),
        ),
    )


def _coverage_grade(rsrp: float | None) -> str:
    if rsrp is None:
        return "无数据"
    if rsrp >= -90:
        return "优"
    if rsrp >= -100:
        return "良"
    if rsrp >= -105:
        return "中"
    return "差"


def _quality_grade(sinr: float | None) -> str:
    if sinr is None:
        return "无数据"
    if sinr >= 20:
        return "优"
    if sinr >= 10:
        return "良"
    if sinr >= 0:
        return "中"
    return "差"


def _issues(
    point: Any,
    serving_rows: Sequence[Any],
    perf: Any,
    voices: Sequence[Any],
    events: Sequence[Any],
) -> list[str]:
    result: list[str] = []
    rsrp_values = _values(serving_rows, "rsrp")
    rsrp = _avg(rsrp_values) if rsrp_values else _num(_get(point, "rsrp_avg"))
    sinr_values = _values(serving_rows, "sinr")
    sinr = _avg(sinr_values) if sinr_values else _num(_get(point, "sinr_avg"))
    rsrq = _avg(_values(serving_rows, "rsrq")) or _num(_get(point, "rsrq_avg"))
    if rsrp is not None and rsrp < -105:
        result.append("RSRP 弱覆盖")
    elif rsrp is not None and rsrp < -95:
        result.append("RSRP 覆盖一般")
    if sinr is not None and sinr < 0:
        result.append("SINR 严重干扰")
    elif sinr is not None and sinr < 5:
        result.append("SINR 干扰风险")
    if rsrq is not None and rsrq < -15:
        result.append("RSRQ 质量偏差")
    ping_loss = _num(_get(perf, "ping_loss")) if perf is not None else None
    if ping_loss is not None and ping_loss > 3:
        result.append("Ping 丢包偏高")
    download = _num(_get(perf, "download_speed")) if perf is not None else None
    if download is not None and download < 10:
        result.append("下载速率偏低")
    stats = _voice_stats(voices)
    if stats["dropped"]:
        result.append(f"掉话 {stats['dropped']} 次")
    if stats["avg_mos"] is not None and stats["avg_mos"] < 2.5:
        result.append("MOS 偏低")
    event_types = {
        _label(EVENT_TYPE, _get(row, "event_type"), _text(_get(row, "event_type")))
        for row in events
        if _get(row, "event_type")
    }
    for event_type in sorted(event_types):
        result.append(f"事件：{event_type}")
    return result


def _build_analyses(
    points: Sequence[Any],
    serving_by_point: Mapping[int, Sequence[Any]],
    neighbor_by_point: Mapping[int, Sequence[Any]],
    event_by_point: Mapping[int, Sequence[Any]],
    performance_by_point: Mapping[int, Any],
    voice_by_point: Mapping[int, Sequence[Any]],
    gnss_by_point: Mapping[int, Sequence[Any]],
    satellite_by_point: Mapping[int, Sequence[Any]],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, point in enumerate(points):
        try:
            point_id = int(_get(point, "point_id"))
        except (TypeError, ValueError):
            point_id = -(index + 1)
        serving_rows = _sorted_rows(serving_by_point.get(point_id, ()), "sample_time")
        neighbor_rows = _sorted_rows(neighbor_by_point.get(point_id, ()), "sample_time")
        event_rows = _sorted_rows(event_by_point.get(point_id, ()), "event_time")
        voice_rows = _sorted_rows(voice_by_point.get(point_id, ()), "test_time")
        perf = performance_by_point.get(point_id)
        gnss = _latest_gnss(list(gnss_by_point.get(point_id, ())))
        satellites = _sorted_rows(satellite_by_point.get(point_id, ()), "sample_time")
        rsrp_values = _values(serving_rows, "rsrp")
        sinr_values = _values(serving_rows, "sinr")
        rsrq_values = _values(serving_rows, "rsrq")
        throughput_values = _values(serving_rows, "mac_throughput")
        rsrp_avg = _avg(rsrp_values)
        if rsrp_avg is None:
            rsrp_avg = _num(_get(point, "rsrp_avg"))
        sinr_avg = _avg(sinr_values)
        if sinr_avg is None:
            sinr_avg = _num(_get(point, "sinr_avg"))
        rsrq_avg = _avg(rsrq_values)
        if rsrq_avg is None:
            rsrq_avg = _num(_get(point, "rsrq_avg"))
        sample_count = len(serving_rows)
        if not sample_count:
            sample_count = int(_num(_get(point, "serving_sample_cnt")) or 0)
        voice_stats = _voice_stats(voice_rows)
        if not voice_rows:
            calls = int(_num(_get(point, "call_cnt")) or 0)
            connected = int(_num(_get(point, "call_ok_cnt")) or 0)
            voice_stats = {
                "calls": calls,
                "connected": connected,
                "dropped": max(0, calls - connected),
                "other": 0,
                "avg_mos": _num(_get(point, "avg_call_quality")),
                "duration": None,
            }
        result.append(
            {
                "index": index + 1,
                "point_id": point_id,
                "point": point,
                "floor": _text(_get(point, "floor")),
                "name": _text(_get(point, "point_name")),
                "serving": serving_rows,
                "neighbors": neighbor_rows,
                "events": event_rows,
                "voices": voice_rows,
                "perf": perf,
                "gnss": gnss,
                "satellites": satellites,
                "rsrp_values": rsrp_values,
                "sinr_values": sinr_values,
                "rsrq_values": rsrq_values,
                "throughput_values": throughput_values,
                "rsrp_avg": rsrp_avg,
                "rsrp_min": min(rsrp_values) if rsrp_values else _num(_get(point, "rsrp_min")),
                "rsrp_max": max(rsrp_values) if rsrp_values else _num(_get(point, "rsrp_max")),
                "sinr_avg": sinr_avg,
                "rsrq_avg": rsrq_avg,
                "throughput_avg": _avg(throughput_values)
                or _num(_get(point, "dl_throughput_avg")),
                "sample_count": sample_count,
                "photo_count": int(_num(_get(point, "photo_count")) or 0),
                "voice_stats": voice_stats,
                "issues": _issues(point, serving_rows, perf, voice_rows, event_rows),
                "coverage_grade": _coverage_grade(rsrp_avg),
                "quality_grade": _quality_grade(sinr_avg),
            }
        )
    return result


def _stat_row(label: str, values: Sequence[float], unit: str) -> tuple[str, ...]:
    if not values:
        return (label, "0", "—", "—", "—", "—", "—", "—", unit)
    return (
        label,
        str(len(values)),
        _fmt(_avg(values), "", 2),
        _fmt(min(values), "", 2),
        _fmt(_quantile(values, 0.10), "", 2),
        _fmt(_quantile(values, 0.50), "", 2),
        _fmt(_quantile(values, 0.90), "", 2),
        _fmt(max(values), "", 2),
        unit,
    )


def _voice_from_analyses(analyses: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    calls = sum(int(item["voice_stats"]["calls"]) for item in analyses)
    connected = sum(int(item["voice_stats"]["connected"]) for item in analyses)
    dropped = sum(int(item["voice_stats"]["dropped"]) for item in analyses)
    mos = [
        float(item["voice_stats"]["avg_mos"])
        for item in analyses
        if item["voice_stats"].get("avg_mos") is not None
    ]
    duration = [
        float(item["voice_stats"]["duration"])
        for item in analyses
        if item["voice_stats"].get("duration") is not None
    ]
    return {
        "calls": calls,
        "connected": connected,
        "dropped": dropped,
        "other": max(0, calls - connected - dropped),
        "avg_mos": _avg(mos),
        "duration": sum(duration) if duration else None,
    }


def _event_counts(
    events: Sequence[Any],
    aggregate_events: Mapping[str, Any],
) -> Counter[str]:
    if events:
        return Counter(
            _label(EVENT_TYPE, _get(row, "event_type"), _text(_get(row, "event_type")))
            for row in events
            if _get(row, "event_type")
        )
    return Counter(
        {
            _label(EVENT_TYPE, key, str(key)): int(value or 0)
            for key, value in aggregate_events.items()
        }
    )


def _summary_section(
    *,
    project: Mapping[str, Any],
    stats: Mapping[str, Any],
    aggregate_serving: Mapping[str, Any],
    aggregate_performance: Mapping[str, Any],
    aggregate_events: Mapping[str, Any],
    analyses: Sequence[Mapping[str, Any]],
    serving_rows: Sequence[Any],
    performance_rows: Sequence[Any],
    voices: Sequence[Any],
    events: Sequence[Any],
    floor: str | None,
    generated: str,
    heatmap_count: int,
) -> str:
    total = len(analyses) or int(stats.get("total") or 0)
    done = sum(1 for item in analyses if _text(_get(item["point"], "test_status")) == "done")
    failed = sum(1 for item in analyses if _text(_get(item["point"], "test_status")) == "failed")
    pending = sum(1 for item in analyses if _text(_get(item["point"], "test_status")) == "pending")
    testing = sum(1 for item in analyses if _text(_get(item["point"], "test_status")) == "testing")
    skipped = sum(1 for item in analyses if _text(_get(item["point"], "test_status")) == "skipped")
    if not analyses:
        done = int(stats.get("done") or 0)
        failed = int(stats.get("failed") or 0)
        pending = int(stats.get("pending") or 0)
        testing = int(stats.get("testing") or 0)
        skipped = int(stats.get("skipped") or 0)
    scope = f"楼层 {floor}" if floor else "全工程"
    completed = done + failed + skipped
    rsrp_values = _values(serving_rows, "rsrp")
    rsrq_values = _values(serving_rows, "rsrq")
    sinr_values = _values(serving_rows, "sinr")
    rssi_values = _values(serving_rows, "rssi")
    throughput_values = _values(serving_rows, "mac_throughput")
    rsrp_avg = _avg(rsrp_values)
    if rsrp_avg is None:
        rsrp_avg = _num(aggregate_serving.get("rsrp_avg"))
    sinr_avg = _avg(sinr_values)
    if sinr_avg is None:
        sinr_avg = _num(aggregate_serving.get("sinr_avg"))
    weak_points = sum(
        1
        for item in analyses
        if item["rsrp_avg"] is not None and float(item["rsrp_avg"]) < -105
    )
    no_sample = sum(1 for item in analyses if int(item["sample_count"]) <= 0)
    perf_values = {
        "ping": _values(performance_rows, "ping_avg"),
        "loss": _values(performance_rows, "ping_loss"),
        "download": _values(performance_rows, "download_speed"),
        "upload": _values(performance_rows, "upload_speed"),
    }
    perf_avg = {key: _avg(values) for key, values in perf_values.items()}
    for key, aggregate_key in (
        ("ping", "ping_avg"),
        ("loss", "ping_loss_avg"),
        ("download", "download_avg"),
        ("upload", "upload_avg"),
    ):
        if perf_avg[key] is None:
            perf_avg[key] = _num(aggregate_performance.get(aggregate_key))
    voice_stats = _voice_stats(voices) if voices else _voice_from_analyses(analyses)
    event_counts = _event_counts(events, aggregate_events)
    event_total = sum(event_counts.values())
    gnss_count = sum(1 for item in analyses if item["gnss"] is not None)
    photo_count = sum(int(_num(_get(item["point"], "photo_count")) or 0) for item in analyses)
    issue_points = [item for item in analyses if item["issues"]]
    issue_count = sum(len(item["issues"]) for item in analyses)
    kpi = _kpi_cells(
        (
            ("点位完成率", _pct(done, total), f"完成 {done} / 共 {total}，待测 {pending}"),
            ("RSRP 均值", _fmt(rsrp_avg, " dBm"), f"样本 {len(rsrp_values)} 条"),
            ("弱覆盖点位", str(weak_points), "RSRP 均值 < -105 dBm"),
            ("SINR 均值", _fmt(sinr_avg, " dB"), f"样本 {len(sinr_values)} 条"),
            (
                "下载 / 上传",
                f"{_fmt(perf_avg['download'])} / {_fmt(perf_avg['upload'])}",
                "Mbps，按性能测试点平均",
            ),
            ("射频事件", str(event_total), f"涉及 {len(issue_points)} 个问题点位"),
            ("接通率", _pct(voice_stats["connected"], voice_stats["calls"]), f"共 {voice_stats['calls']} 次拨测"),
            ("室内热力图", str(heatmap_count), "报告末尾按图层/指标附页"),
        )
    )

    project_rows = (
        ("工程编号", _get(project, "project_no")),
        ("站点名称", _get(project, "site_name")),
        ("运营商", _label(OPERATOR, _get(project, "operator"), "未指定")),
        ("测试规范", _get(project, "test_spec")),
        ("工程状态", _label(PROJECT_STATUS, _get(project, "status"), _text(_get(project, "status")))),
        ("统计范围", scope),
        ("报告生成时间", generated),
        ("数据来源", "survey_data.db（只读导出）"),
    )
    progress_rows = (
        ("点位总数", total),
        ("已完成", done),
        ("测试中", testing),
        ("待测", pending),
        ("失败", failed),
        ("跳过", skipped),
        ("完成率", _pct(completed, total)),
    )
    rf_table = _table(
        ["指标", "样本数", "均值", "最小", "P10", "P50", "P90", "最大", "单位"],
        (
            _stat_row("RSRP", rsrp_values, "dBm"),
            _stat_row("RSRQ", rsrq_values, "dB"),
            _stat_row("SINR", sinr_values, "dB"),
            _stat_row("RSSI", rssi_values, "dBm"),
            _stat_row("MAC 下行吞吐", throughput_values, "Mbps"),
        ),
        classes="compact",
        empty_text="暂无射频样本",
    )
    perf_table = _table(
        ["指标", "均值", "测试点位数", "说明"],
        (
            ("Ping 时延", _fmt(perf_avg["ping"], " ms"), len(perf_values["ping"]), "越小越好"),
            ("Ping 丢包率", _fmt(perf_avg["loss"], " %"), len(perf_values["loss"]), "> 3% 视为偏高"),
            ("下载速率", _fmt(perf_avg["download"], " Mbps"), len(perf_values["download"]), "现场网络实测"),
            ("上传速率", _fmt(perf_avg["upload"], " Mbps"), len(perf_values["upload"]), "现场网络实测"),
        ),
        classes="compact",
        empty_text="暂无性能测试数据",
    )
    voice_table = _table(
        ["指标", "数值", "说明"],
        (
            ("拨测总次数", voice_stats["calls"], "含点位记录与逐条拨测明细"),
            ("接通次数", voice_stats["connected"], "call_result = connected"),
            ("掉话次数", voice_stats["dropped"], "call_result = dropped"),
            ("其他结果", voice_stats["other"], "未接通/失败/无结果"),
            ("接通率", _pct(voice_stats["connected"], voice_stats["calls"]), "接通 / 总次数"),
            ("平均 MOS", _fmt(voice_stats["avg_mos"]), "仅统计有质量打分的记录"),
            ("总通话时长", _fmt(voice_stats["duration"], " s"), "仅统计有通话时长的记录"),
        ),
        classes="compact",
        empty_text="暂无语音拨测数据",
    )
    integrity_table = _table(
        ["检查项", "结果", "说明"],
        (
            ("点位总数", total, "报告覆盖的全部点位"),
            ("有射频样本的点位", total - no_sample, f"无样本 {no_sample} 个"),
            ("射频样本记录", len(serving_rows), "服务小区逐样本"),
            ("性能测试点位", len(perf_values["download"]), "有下载速率记录"),
            ("语音拨测记录", voice_stats["calls"], "逐条拨测记录"),
            ("有定位的点位", gnss_count, "最新 GNSS 定位可用"),
            ("照片数量", photo_count, "点位四周照片"),
            ("射频事件", event_total, "切换/掉线/弱覆盖等事件"),
            ("诊断项合计", issue_count, f"涉及 {len(issue_points)} 个点位"),
            ("室内热力图", heatmap_count, "报告末尾附页数量"),
        ),
        classes="compact",
    )

    floors: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for item in analyses:
        floors[item["floor"] or "未标注楼层"].append(item)
    floor_rows: list[tuple[Any, ...]] = []
    for floor_name in sorted(floors):
        items = floors[floor_name]
        floor_serving = [row for item in items for row in item["serving"]]
        floor_rsrp = _values(floor_serving, "rsrp")
        floor_sinr = _values(floor_serving, "sinr")
        floor_download = [
            float(item["perf"]["download_speed"])
            for item in items
            if item["perf"] is not None and _num(_get(item["perf"], "download_speed")) is not None
        ]
        if not floor_download:
            floor_download = [
                float(_get(item["point"], "download_speed"))
                for item in items
                if _num(_get(item["point"], "download_speed")) is not None
            ]
        floor_rows.append(
            (
                floor_name,
                len(items),
                sum(1 for item in items if _text(_get(item["point"], "test_status")) == "done"),
                sum(int(item["sample_count"]) for item in items),
                _fmt(_avg(floor_rsrp), " dBm"),
                _fmt(min(floor_rsrp), " dBm") if floor_rsrp else "—",
                _fmt(_avg(floor_sinr), " dB"),
                _fmt(_avg(floor_download), " Mbps"),
                sum(int(item["voice_stats"]["calls"]) for item in items),
                sum(len(item["events"]) for item in items),
                sum(1 for item in items if item["issues"]),
            )
        )
    floor_table = _table(
        ["楼层", "点位", "完成", "采样", "RSRP均值", "RSRP最差", "SINR均值", "下载均值", "拨测", "事件", "问题点位"],
        floor_rows,
        classes="compact",
        empty_text="暂无点位数据",
    )
    cell_groups = _cell_groups(serving_rows)
    cell_table = _table(
        ["PCI", "CI", "eNB", "EARFCN", "频段", "样本", "点位", "RSRP均值", "RSRP最差", "SINR均值", "MAC吞吐"],
        (
            (
                item["pci"] or "—",
                item["ci"] or "—",
                item["enb"] or "—",
                item["earfcn"] or "—",
                item["band"] or "—",
                item["count"],
                item["points"],
                _fmt(item["rsrp_avg"]),
                _fmt(item["rsrp_min"]),
                _fmt(item["sinr_avg"]),
                _fmt(item["throughput_avg"]),
            )
            for item in cell_groups
        ),
        limit=50,
        classes="compact",
        empty_text="暂无服务小区样本",
    )
    cell_limit_note = (
        f"<p class='hint'>服务小区清单仅列样本数最多的前 50 组，共 {len(cell_groups)} 组。</p>"
        if len(cell_groups) > 50
        else ""
    )

    band_groups: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in serving_rows:
        band_groups[
            (_text(_get(row, "band")), _text(_get(row, "earfcn_dl")))
        ].append(row)
    band_rows: list[tuple[Any, ...]] = []
    for (band, earfcn), items in band_groups.items():
        point_ids = {
            int(_get(item, "point_id"))
            for item in items
            if _num(_get(item, "point_id")) is not None
        }
        rsrp = _values(items, "rsrp")
        band_rows.append(
            (
                band or "未知",
                earfcn or "—",
                len(items),
                len(point_ids),
                _fmt(_avg(rsrp)),
                _fmt(min(rsrp)) if rsrp else "—",
                _fmt(_avg(_values(items, "sinr"))),
                _fmt(_avg(_values(items, "mac_throughput"))),
            )
        )
    band_rows.sort(key=lambda row: (-int(row[2]), str(row[0])))
    band_table = _table(
        ["频段", "EARFCN", "样本", "点位", "RSRP均值", "RSRP最差", "SINR均值", "MAC吞吐"],
        band_rows,
        classes="compact",
        empty_text="暂无频段样本",
    )
    problem_rows = sorted(
        (item for item in analyses if item["issues"]),
        key=lambda item: (
            item["rsrp_avg"] is None,
            item["rsrp_avg"] if item["rsrp_avg"] is not None else 0.0,
        ),
    )
    problem_table = _table(
        ["#", "楼层", "点位", "覆盖", "RSRP", "SINR", "问题 / 事件", "状态"],
        (
            (
                index + 1,
                item["floor"],
                item["name"],
                item["coverage_grade"],
                _fmt(item["rsrp_avg"], " dBm"),
                _fmt(item["sinr_avg"], " dB"),
                "；".join(item["issues"]),
                _label(POINT_STATUS, _get(item["point"], "test_status"), _text(_get(item["point"], "test_status"))),
            )
            for index, item in enumerate(problem_rows)
        ),
        classes="compact",
        empty_text="未发现达到诊断阈值的点位",
    )

    overview_table = _table(
        [
            "#", "楼层", "点位", "类型", "状态", "采样", "RSRP均值", "RSRP最小",
            "RSRQ", "SINR", "MAC吞吐", "Ping", "丢包%", "下载", "上传", "拨测", "事件", "问题",
        ],
        (
            (
                item["index"],
                item["floor"],
                item["name"],
                _label(POINT_TYPE, _get(item["point"], "point_type"), _text(_get(item["point"], "point_type"))),
                _label(POINT_STATUS, _get(item["point"], "test_status"), _text(_get(item["point"], "test_status"))),
                item["sample_count"],
                _fmt(item["rsrp_avg"]),
                _fmt(item["rsrp_min"]),
                _fmt(item["rsrq_avg"]),
                _fmt(item["sinr_avg"]),
                _fmt(item["throughput_avg"]),
                _fmt(_get(item["perf"], "ping_avg")),
                _fmt(_get(item["perf"], "ping_loss")),
                _fmt(_get(item["perf"], "download_speed")),
                _fmt(_get(item["perf"], "upload_speed")),
                item["voice_stats"]["calls"],
                len(item["events"]),
                len(item["issues"]),
            )
            for item in analyses
        ),
        classes="compact",
        empty_text="暂无点位",
    )
    return f"""
<h1>4G 室内分布工程测试报告</h1>
<p class="subtitle">{_esc(_get(project, "project_no"))} · {_esc(_get(project, "site_name"))} · {_esc(scope)}</p>
<p class="hint">数据来源：survey_data.db；报告由 4G 勘测助手自动生成。生成时间：{_esc(generated)}。</p>
{kpi}
<h2>一、总体概况</h2>
<h3>1.1 工程信息与测试进度</h3>
<table class="layout"><tr>
<td style="width:52%">{_kv_table(project_rows)}</td>
<td style="width:48%">{_kv_table(progress_rows)}</td>
</tr></table>
<h3>1.2 射频指标统计</h3>
<p class="hint">按全部服务小区逐样本统计；P10/P50/P90 为分位数，可快速判断覆盖/质量分布。</p>
{rf_table}
<h3>1.3 网络性能</h3>
{perf_table}
<h3>1.4 语音拨测</h3>
{voice_table}
<h3>1.5 数据完整性检查</h3>
{integrity_table}
<h3>1.6 分楼层汇总</h3>
{floor_table}
<h3>1.7 服务小区分布</h3>
{cell_limit_note}
{cell_table}
<h3>1.8 频段汇总</h3>
{band_table}
<h3>1.9 问题点位清单</h3>
<p class="hint">诊断阈值：RSRP &lt; -105 dBm 弱覆盖、SINR &lt; 0 dB 严重干扰、丢包 &gt; 3%、下载 &lt; 10 Mbps；阈值为工程经验值，请结合现场复核。</p>
{problem_table}
<h2 class="page-break">二、点位总览</h2>
<p class="hint">共 {total} 个点位；本表列出全部点位的射频、性能、拨测与问题计数，逐点详细数据见第三章。</p>
{overview_table}
"""


def _short_time(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    return text[5:19] if len(text) >= 19 else text


def _point_section(
    item: Mapping[str, Any],
    *,
    max_samples: int,
    max_neighbors: int,
    resources: dict[str, QImage],
    page_break: bool = True,
) -> str:
    point = item["point"]
    serving = list(item["serving"])
    labels = [_short_time(_get(row, "sample_time")) or str(index + 1) for index, row in enumerate(serving)]
    rsrp_values = [float(_get(row, "rsrp")) if _num(_get(row, "rsrp")) is not None else None for row in serving]
    sinr_values = [float(_get(row, "sinr")) if _num(_get(row, "sinr")) is not None else None for row in serving]
    chart_keys: list[str] = []
    if len(serving) >= 2 and any(value is not None for value in rsrp_values):
        key = f"point_{item['point_id']}_rsrp"
        if _add_image(
            resources,
            key,
            render_line_chart(
                [ReportChartSeries("RSRP", rsrp_values, "#2563eb", labels)],
                title="RSRP 采样趋势",
                subtitle=f"{item['floor']} / {item['name']}",
                unit="dBm",
                width=760,
                height=260,
                reference_lines=((-105.0, "弱覆盖阈值 -105 dBm", "#dc2626"),),
            ),
        ):
            chart_keys.append(key)
    if len(serving) >= 2 and any(value is not None for value in sinr_values):
        key = f"point_{item['point_id']}_sinr"
        if _add_image(
            resources,
            key,
            render_line_chart(
                [ReportChartSeries("SINR", sinr_values, "#16a34a", labels)],
                title="SINR 采样趋势",
                subtitle=f"{item['floor']} / {item['name']}",
                unit="dB",
                width=760,
                height=260,
                reference_lines=((0.0, "干扰阈值 0 dB", "#dc2626"),),
            ),
        ):
            chart_keys.append(key)
    css = "point-title page-break" if page_break else "point-title"
    if len(chart_keys) >= 2:
        pair_key = _pair_resources(resources, chart_keys[0], chart_keys[1])
        chart_html = _image(pair_key, 760) if pair_key else ""
    elif chart_keys:
        chart_html = _image(chart_keys[0], 760)
    else:
        chart_html = "<p class='hint'>该点位有效射频样本不足 2 条，无法绘制趋势图；请检查采集记录。</p>"

    perf = item["perf"]
    basic_rows = (
        ("楼层", item["floor"]),
        ("点位名称", item["name"]),
        ("点位类型", _label(POINT_TYPE, _get(point, "point_type"), _text(_get(point, "point_type")))),
        ("测试状态", _label(POINT_STATUS, _get(point, "test_status"), _text(_get(point, "test_status")))),
        ("位置描述", _get(point, "location_desc")),
        ("备注", _get(point, "remark")),
        ("服务小区样本", item["sample_count"]),
        ("最后采样时间", _get(serving[-1], "sample_time") if serving else _get(point, "last_sample_time")),
        ("性能测试时间", _get(perf, "test_time") if perf is not None else _get(point, "perf_test_time")),
        ("照片数量", item["photo_count"]),
    )
    kpi = _kpi_cells(
        (
            ("RSRP 均值", _fmt(item["rsrp_avg"], " dBm"), f"覆盖 {item['coverage_grade']}"),
            ("SINR 均值", _fmt(item["sinr_avg"], " dB"), f"质量 {item['quality_grade']}"),
            ("MAC 下行吞吐", _fmt(item["throughput_avg"], " Mbps"), f"{item['sample_count']} 条样本"),
            (
                "Ping / 丢包",
                f"{_fmt(_get(perf, 'ping_avg'), ' ms')} / {_fmt(_get(perf, 'ping_loss'), ' %')}",
                "性能测试",
            ),
            (
                "下载 / 上传",
                f"{_fmt(_get(perf, 'download_speed'))} / {_fmt(_get(perf, 'upload_speed'))}",
                "Mbps",
            ),
            (
                "拨测 / 接通率",
                f"{item['voice_stats']['calls']} / {_pct(item['voice_stats']['connected'], item['voice_stats']['calls'])}",
                f"掉话 {item['voice_stats']['dropped']} 次",
            ),
            ("平均 MOS", _fmt(item["voice_stats"]["avg_mos"]), "语音质量"),
            ("事件 / 问题", f"{len(item['events'])} / {len(item['issues'])}", "射频事件与诊断项"),
        )
    )
    serving_dist_table = _table(
        ["PCI", "CI", "EARFCN", "频段", "样本", "RSRP均值", "RSRP最小", "SINR均值", "MAC吞吐"],
        (
            (
                row["pci"] or "—",
                row["ci"] or "—",
                row["earfcn"] or "—",
                row["band"] or "—",
                row["count"],
                _fmt(row["rsrp_avg"]),
                _fmt(row["rsrp_min"]),
                _fmt(row["sinr_avg"]),
                _fmt(row["throughput_avg"]),
            )
            for row in _cell_groups(serving)[:5]
        ),
        classes="compact",
        empty_text="该点位没有服务小区采样记录",
    )

    neighbor_table = _table(
        ["PCI", "EARFCN", "频段", "样本", "RSRP均值", "RSRP最强", "同频", "切换候选"],
        (
            (
                row["pci"] or "—",
                row["earfcn"] or "—",
                row["band"] or "—",
                row["count"],
                _fmt(row["rsrp_avg"]),
                _fmt(row["rsrp_max"]),
                row["same_freq"],
                row["handover"],
            )
            for row in _neighbor_groups(item["neighbors"])[:max_neighbors]
        ),
        classes="compact",
        empty_text="没有邻区测量记录",
    )
    sample_rows = serving[: max(0, int(max_samples))]
    sample_limit_note = (
        f"<p class='hint'>仅列前 {max_samples} 条服务小区样本，共 {len(serving)} 条；完整明细请导出 CSV。</p>"
        if len(serving) > max_samples
        else ""
    )
    sample_table = _table(
        ["时间", "PCI", "CI", "EARFCN", "频段", "RSRP", "RSRQ", "SINR", "RSSI", "MAC吞吐", "BLER"],
        (
            (
                _get(row, "sample_time"),
                _get(row, "pci"),
                _get(row, "ci"),
                _get(row, "earfcn_dl"),
                _get(row, "band"),
                _fmt(_get(row, "rsrp")),
                _fmt(_get(row, "rsrq")),
                _fmt(_get(row, "sinr")),
                _fmt(_get(row, "rssi")),
                _fmt(_get(row, "mac_throughput")),
                _fmt(_get(row, "bler"), digits=4),
            )
            for row in sample_rows
        ),
        classes="compact",
        empty_text="该点位没有服务小区采样记录",
    )
    voice_table = _table(
        ["序号", "测试时间", "通话(s)", "MOS", "结果"],
        (
            (
                _get(row, "call_index"),
                _get(row, "test_time"),
                _fmt(_get(row, "call_duration")),
                _fmt(_get(row, "call_quality")),
                _label(CALL_RESULT, _get(row, "call_result"), _text(_get(row, "call_result"))),
            )
            for row in item["voices"]
        ),
        classes="compact",
        empty_text="没有语音拨测记录",
    )
    event_table = _table(
        ["事件时间", "类型", "详情", "切换前PCI", "切换后PCI", "RSRP前", "SINR前"],
        (
            (
                _get(row, "event_time"),
                _label(EVENT_TYPE, _get(row, "event_type"), _text(_get(row, "event_type"))),
                _get(row, "event_detail"),
                _get(row, "before_pci"),
                _get(row, "after_pci"),
                _fmt(_get(row, "rsrp_before")),
                _fmt(_get(row, "sinr_before")),
            )
            for row in item["events"]
        ),
        classes="compact",
        empty_text="没有射频事件",
    )
    gnss = item["gnss"]
    gnss_table = _table(
        ["项目", "内容"],
        (
            ("定位来源", _get(gnss, "provider")),
            ("纬度", _fmt(_get(gnss, "latitude"), digits=6) if gnss else _get(point, "gnss_latitude")),
            ("经度", _fmt(_get(gnss, "longitude"), digits=6) if gnss else _get(point, "gnss_longitude")),
            ("海拔", _fmt(_get(gnss, "altitude"), " m")),
            ("水平精度", _fmt(_get(gnss, "accuracy_h"), " m")),
            ("可见 / 定位卫星", f"{_fmt_int(_get(gnss, 'satellite_count'))} / {_fmt_int(_get(gnss, 'used_in_fix'))}"),
            ("最强 / 平均 CN0", f"{_fmt(_get(gnss, 'max_cn0'), ' dBHz')} / {_fmt(_get(gnss, 'mean_cn0'), ' dBHz')}"),
            ("定位时间", _get(gnss, "fix_time") or _get(point, "gnss_fix_time")),
        ),
        classes="compact",
        empty_text="没有 GNSS 定位记录",
    )
    satellite_table = _table(
        ["星座", "SVID", "CN0", "仰角", "方位角", "参与定位", "采样时间"],
        (
            (
                _label(GNSS_CONSTELLATION, _get(row, "constellation"), _text(_get(row, "constellation"))),
                _get(row, "svid"),
                _fmt(_get(row, "cn0")),
                _fmt(_get(row, "elevation")),
                _fmt(_get(row, "azimuth")),
                _bool_text(_get(row, "used_in_fix")),
                _get(row, "sample_time"),
            )
            for row in item["satellites"][:16]
        ),
        classes="compact",
        empty_text="没有卫星明细记录",
    )
    issue_text = "；".join(item["issues"]) if item["issues"] else "未触发诊断阈值。"
    status_text = _label(POINT_STATUS, _get(point, "test_status"), _text(_get(point, "test_status")))
    return f"""
<h3 class="{css}">点位 {item['index']:02d} · {_esc(item['floor'])} / {_esc(item['name'])}</h3>
<p class="hint">点位 ID：{item['point_id']}；状态：{_esc(status_text)}；本页包含基础信息、KPI、趋势图、服务小区/邻区、样本、拨测、事件与定位。</p>
{kpi}
<table class="layout"><tr>
<td style="width:56%">{_kv_table(basic_rows)}</td>
<td style="width:44%"><div class="diagnosis"><b>诊断结论</b><br>{_esc(issue_text)}</div></td>
</tr></table>
{chart_html}
<h4>服务小区分布（前 5 组）</h4>
{serving_dist_table}
<h4>邻区测量（前 {max_neighbors} 组）</h4>
{neighbor_table}
<h4>服务小区采样明细</h4>
{sample_limit_note}
{sample_table}
<h4>语音拨测</h4>
{voice_table}
<h4>射频事件</h4>
{event_table}
<h4>GNSS 定位</h4>
<table class="layout"><tr>
<td style="width:46%">{gnss_table}</td>
<td style="width:54%">{satellite_table}</td>
</tr></table>
"""


def _charts_section(
    *,
    analyses: Sequence[Mapping[str, Any]],
    serving_rows: Sequence[Any],
    performance_rows: Sequence[Any],
    resources: dict[str, QImage],
) -> str:
    chart_keys: list[str] = []

    def add(key: str, image: QImage | None) -> None:
        if _add_image(resources, key, image):
            chart_keys.append(key)

    rsrp = _values(serving_rows, "rsrp")
    if rsrp:
        add(
            "chart_rsrp_hist",
            render_histogram(
                rsrp,
                title="RSRP 分布",
                subtitle=f"n = {len(rsrp)}，均值 {_fmt(_avg(rsrp))} dBm",
                unit="dBm",
                bins=14,
                width=760,
                height=320,
                color="#2563eb",
            ),
        )
    sinr = _values(serving_rows, "sinr")
    if sinr:
        add(
            "chart_sinr_hist",
            render_histogram(
                sinr,
                title="SINR 分布",
                subtitle=f"n = {len(sinr)}，均值 {_fmt(_avg(sinr))} dB",
                unit="dB",
                bins=12,
                width=760,
                height=320,
                color="#16a34a",
            ),
        )
    coverage_counts = Counter(item["coverage_grade"] for item in analyses)
    if coverage_counts:
        order = [name for name in ("优", "良", "中", "差", "无数据") if coverage_counts.get(name)]
        values = [coverage_counts[name] for name in order]
        add(
            "chart_coverage_donut",
            render_pie_chart(
                order,
                values,
                title="点位覆盖等级",
                subtitle=f"共 {sum(values)} 个点位",
                width=600,
                height=360,
            ),
        )
    point_rsrp = [
        (f"{item['name']}（{item['floor']}）", float(item["rsrp_avg"]))
        for item in analyses
        if item["rsrp_avg"] is not None
    ]
    point_rsrp.sort(key=lambda pair: pair[1])
    if point_rsrp:
        add(
            "chart_point_rsrp",
            render_bar_chart(
                [pair[0] for pair in point_rsrp[:20]],
                [pair[1] for pair in point_rsrp[:20]],
                title="点位 RSRP 均值（最差 20 个）",
                subtitle="按 RSRP 升序排列，越靠上越需要关注",
                unit="dBm",
                width=760,
                height=max(320, len(point_rsrp[:20]) * 26 + 100),
                color="#2563eb",
            ),
        )

    download_points = [
        (f"{item['name']}（{item['floor']}）", float(_get(item["perf"], "download_speed")))
        for item in analyses
        if item["perf"] is not None and _num(_get(item["perf"], "download_speed")) is not None
    ]
    download_points.sort(key=lambda pair: pair[1])
    if download_points:
        add(
            "chart_point_download",
            render_bar_chart(
                [pair[0] for pair in download_points[:20]],
                [pair[1] for pair in download_points[:20]],
                title="点位下载速率（最低 20 个）",
                subtitle="Mbps，按下载速率升序排列",
                unit="Mbps",
                width=760,
                height=max(320, len(download_points[:20]) * 26 + 100),
                color="#0891b2",
            ),
        )
    if performance_rows:
        rows = list(performance_rows)[:12]
        names = [
            _text(_get(row, "point_name") or _get(row, "name") or f"点位 {_get(row, 'point_id')}")
            for row in rows
        ]
        downloads = [
            float(_get(row, "download_speed"))
            if _num(_get(row, "download_speed")) is not None
            else None
            for row in rows
        ]
        uploads = [
            float(_get(row, "upload_speed"))
            if _num(_get(row, "upload_speed")) is not None
            else None
            for row in rows
        ]
        add(
            "chart_perf_download",
            render_bar_chart(
                names,
                downloads,
                title="逐点下载速率（前 12 个点位）",
                subtitle="按测试记录顺序排列",
                unit="Mbps",
                width=760,
                height=max(320, len(rows) * 26 + 100),
                color="#0891b2",
            ),
        )
        add(
            "chart_perf_upload",
            render_bar_chart(
                names,
                uploads,
                title="逐点上传速率（前 12 个点位）",
                subtitle="按测试记录顺序排列",
                unit="Mbps",
                width=760,
                height=max(320, len(rows) * 26 + 100),
                color="#f59e0b",
            ),
        )
    event_counts = Counter(
        _label(EVENT_TYPE, _get(row, "event_type"), _text(_get(row, "event_type")))
        for row in (row for item in analyses for row in item["events"])
        if _get(row, "event_type")
    )
    if event_counts:
        top = event_counts.most_common(10)
        add(
            "chart_events",
            render_bar_chart(
                [pair[0] for pair in top],
                [float(pair[1]) for pair in top],
                title="射频事件类型分布",
                subtitle=f"共 {sum(event_counts.values())} 条事件",
                unit="条",
                width=760,
                height=max(300, len(top) * 30 + 90),
                color="#dc2626",
            ),
        )
    images: list[str] = []
    for index in range(0, len(chart_keys), 2):
        if index + 1 < len(chart_keys):
            pair_key = _pair_resources(resources, chart_keys[index], chart_keys[index + 1])
            if pair_key:
                images.append(_image(pair_key, 760))
        else:
            images.append(_image(chart_keys[index], 760))
    grid = "".join(images) or "<p class='hint'>没有足够数据生成统计图表。</p>"
    return f"""
<h2 class="page-break">四、总体统计图表</h2>
<p class="hint">图表基于服务小区逐样本、性能测试与射频事件数据生成；红色虚线为工程参考阈值，仅供现场优化参考。</p>
{grid}
"""


def _heatmap_section(
    heatmaps: Sequence[HeatmapReportPage],
    resources: dict[str, QImage],
) -> str:
    pages: list[str] = []
    for index, page in enumerate(heatmaps, start=1):
        key = f"heatmap_{index}"
        if not _add_image(resources, key, page.image):
            continue
        legend_key = f"{key}_legend"
        has_legend = page.legend is not None and _add_image(
            resources, legend_key, page.legend
        )
        if has_legend and page.legend is not None:
            resources[key] = _stack_images(page.image, page.legend)
        metadata = (
            "<p class='hint'>" + " · ".join(_esc(item) for item in page.metadata) + "</p>"
            if page.metadata
            else ""
        )
        note = f"<p class='hint'>{_esc(page.note)}</p>" if page.note else ""
        subtitle = f"<p class='subtitle'>{_esc(page.subtitle)}</p>" if page.subtitle else ""
        body = _image(key, min(420, resources[key].width()))
        css = "page-break" if index > 1 else "heatmap-title"
        pages.append(
            f"<h3 class='{css}'>5.{index} {_esc(page.title)}</h3>"
            f"{subtitle}{metadata}{body}{note}"
        )
    if not pages:
        return ""
    return (
        "<h2 class='page-break'>五、室内热力图</h2>"
        "<p class='hint'>热力图由导出时的室内图层与指定指标渲染，放在报告末尾便于对照点位详情；"
        "颜色越偏红表示覆盖/质量越差，具体阈值见图例。</p>"
        + "".join(pages)
    )


_REPORT_STYLE = """
<style>
body { font-family: "Microsoft YaHei", "SimSun"; font-size: 9pt; color: #1f2937; }
h1 { font-size: 22pt; color: #0f172a; margin: 0 0 6px 0; }
h2 { font-size: 15pt; color: #0f172a; border-bottom: 2px solid #2563eb; padding-bottom: 4px; margin: 18px 0 10px 0; }
h3 { font-size: 11pt; color: #1d4ed8; margin: 14px 0 6px 0; }
h4 { font-size: 9.5pt; color: #334155; margin: 12px 0 5px 0; }
p { margin: 4px 0; line-height: 1.5; }
p.subtitle { font-size: 10pt; color: #475569; margin-bottom: 2px; }
p.hint { font-size: 7.5pt; color: #64748b; }
p.figure { margin: 2px 0; line-height: 1; }
p.empty { font-size: 8pt; color: #94a3b8; padding: 5px 0; }
table { width: 100%; border-collapse: collapse; margin: 5px 0 8px 0; }
th, td { border: 1px solid #cbd5e1; padding: 3px 4px; font-size: 7.5pt; vertical-align: top; }
th { background-color: #eef2f7; color: #0f172a; font-weight: bold; }
table.compact td, table.compact th { font-size: 7pt; padding: 2px 3px; }
table.kv th { width: 28%; text-align: left; background-color: #f8fafc; }
table.kv td { text-align: left; }
table.kpi { margin: 8px 0 12px 0; }
table.kpi td { width: 25%; background-color: #f8fafc; border: 1px solid #dbe3ee; padding: 7px; }
.kpi-label { font-size: 7.5pt; color: #64748b; }
.kpi-value { font-size: 13pt; color: #0f172a; font-weight: bold; margin: 2px 0; }
.kpi-note { font-size: 7pt; color: #94a3b8; }
table.layout td { border: none; padding: 0 6px 0 0; vertical-align: top; }
img.chart { border: 1px solid #e2e8f0; }
.diagnosis { background-color: #f8fafc; border: 1px solid #dbe3ee; padding: 8px; font-size: 8pt; }
.legend { padding: 4px; }
.point-title { color: #0f172a; border-bottom: 1px solid #cbd5e1; padding-bottom: 3px; }
.page-break { page-break-before: always; }
</style>
"""


def _flatten_by_point(mapping: Mapping[int, Sequence[Any]], points: Sequence[Any]) -> list[Any]:
    result: list[Any] = []
    for point in points:
        try:
            point_id = int(_get(point, "point_id"))
        except (TypeError, ValueError):
            continue
        result.extend(mapping.get(point_id, ()))
    return result


def _performance_by_point(rows: Iterable[Any]) -> dict[int, Any]:
    result: dict[int, Any] = {}
    for row in rows:
        try:
            point_id = int(_get(row, "point_id"))
        except (TypeError, ValueError):
            continue
        result[point_id] = row
    return result


def build_detailed_report(
    *,
    project: Mapping[str, Any],
    points: Sequence[Any],
    aggregate: Mapping[str, Any] | None = None,
    serving_rows: Sequence[Any] = (),
    neighbor_rows: Sequence[Any] = (),
    performance_rows: Sequence[Any] = (),
    voices: Sequence[Any] = (),
    events: Sequence[Any] = (),
    gnss_rows: Sequence[Any] = (),
    satellite_rows: Sequence[Any] = (),
    serving_by_point: Mapping[int, Sequence[Any]] | None = None,
    neighbor_by_point: Mapping[int, Sequence[Any]] | None = None,
    event_by_point: Mapping[int, Sequence[Any]] | None = None,
    performance_by_point: Mapping[int, Any] | None = None,
    voice_by_point: Mapping[int, Sequence[Any]] | None = None,
    gnss_by_point: Mapping[int, Sequence[Any]] | None = None,
    satellite_by_point: Mapping[int, Sequence[Any]] | None = None,
    heatmaps: Sequence[HeatmapReportPage] = (),
    floor: str | None = None,
    generated_at: str | None = None,
    max_samples: int = 30,
    max_neighbors: int = 8,
) -> DetailedReport:
    """组装详细 PDF 报告。

    调用方既可以传逐样本原始列表（自动按 ``point_id`` 分组），也可以直接传
    已分组的映射；两种方式同时存在时以映射为准。``heatmaps`` 放在报告最后
    一章，每个元素对应一页（或一组）热力图。
    """
    aggregate = dict(aggregate or {})
    stats = dict(aggregate.get("points") or {})
    aggregate_serving = dict(aggregate.get("serving") or {})
    aggregate_performance = dict(aggregate.get("performance") or {})
    aggregate_events = dict(aggregate.get("events") or {})
    serving_map = dict(serving_by_point or _group_by_point(serving_rows))
    neighbor_map = dict(neighbor_by_point or _group_by_point(neighbor_rows))
    event_map = dict(event_by_point or _group_by_point(events))
    voice_map = dict(voice_by_point or _group_by_point(voices))
    gnss_map = dict(gnss_by_point or _group_by_point(gnss_rows))
    satellite_map = dict(satellite_by_point or _group_by_point(satellite_rows))
    perf_map = (
        dict(performance_by_point)
        if performance_by_point is not None
        else _performance_by_point(performance_rows)
    )
    serving_rows = list(serving_rows) or _flatten_by_point(serving_map, points)
    performance_rows = list(performance_rows) or [perf_map[key] for key in perf_map]
    voices = list(voices) or _flatten_by_point(voice_map, points)
    events = list(events) or _flatten_by_point(event_map, points)
    analyses = _build_analyses(
        points,
        serving_map,
        neighbor_map,
        event_map,
        perf_map,
        voice_map,
        gnss_map,
        satellite_map,
    )
    generated = generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    resources: dict[str, QImage] = {}
    summary = _summary_section(
        project=project,
        stats=stats,
        aggregate_serving=aggregate_serving,
        aggregate_performance=aggregate_performance,
        aggregate_events=aggregate_events,
        analyses=analyses,
        serving_rows=serving_rows,
        performance_rows=performance_rows,
        voices=voices,
        events=events,
        floor=floor,
        generated=generated,
        heatmap_count=len(heatmaps),
    )
    point_parts = [
        _point_section(
            item,
            max_samples=max_samples,
            max_neighbors=max_neighbors,
            resources=resources,
            page_break=index > 0,
        )
        for index, item in enumerate(analyses)
    ]
    point_html = (
        "<h2 class='page-break'>三、逐点位详情</h2>"
        "<p class='hint'>每个点位独立分页，包含基础信息、KPI、趋势图、服务小区/邻区、"
        "采样明细、语音拨测、射频事件与 GNSS 定位。无数据的项目明确标注“—”，不填充 0。</p>"
        + "".join(point_parts)
    )
    charts_html = _charts_section(
        analyses=analyses,
        serving_rows=serving_rows,
        performance_rows=performance_rows,
        resources=resources,
    )
    heatmap_html = _heatmap_section(heatmaps, resources)
    html = (
        "<html><head><meta charset='utf-8'>"
        + _REPORT_STYLE
        + "</head><body>"
        + summary
        + point_html
        + charts_html
        + heatmap_html
        + "</body></html>"
    )
    return DetailedReport(html=html, resources=resources)
