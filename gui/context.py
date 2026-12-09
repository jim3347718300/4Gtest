"""界面运行上下文：一次构建全部业务服务，页面只依赖它。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from collector.collect_service import CollectService
from collector.config import CollectorConfig
from collector.errors import CollectorError
from db.database import DatabaseManager
from services.analysis_service import AnalysisService
from services.device_service import DeviceService
from services.heatmap_scan_service import HeatmapScanService
from services.indoor_calibration_service import IndoorCalibrationService
from services.indoor_heatmap_service import IndoorHeatmapService
from services.maintenance_service import MaintenanceService
from services.map_service import MapService
from services.monitor_service import MonitorService
from services.point_template_service import PointTemplateService
from services.project_archive_service import ProjectArchiveService
from services.project_service import ProjectService
from gui.settings import GuiSettings
from services.query_service import QueryService
from services.test_execution_service import TestExecutionService
from services.trace_service import TraceCollectionService


@dataclass
class AppContext:
    """主窗口与各功能页共享的服务容器（界面与数据分离的边界）。"""

    db: DatabaseManager
    config: CollectorConfig
    project_service: ProjectService
    query_service: QueryService
    point_service: PointTemplateService
    map_service: MapService
    indoor_calibration_service: IndoorCalibrationService
    indoor_heatmap_service: IndoorHeatmapService
    heatmap_scan_service: HeatmapScanService
    maintenance_service: MaintenanceService
    archive_service: ProjectArchiveService
    device_service: DeviceService | None = None
    device_error: str = ""
    collect_service: CollectService | None = None
    collect_error: str = ""
    execution_service: TestExecutionService | None = None
    monitor_service: MonitorService | None = None
    analysis_service: AnalysisService | None = None
    trace_service: TraceCollectionService | None = None
    settings: GuiSettings | None = None

    @property
    def db_path(self) -> Path | None:
        return self.db.db_path

    @property
    def adb_text(self) -> str:
        if self.device_service is None:
            return self.device_error or "adb 不可用"
        return str(self.device_service.client.adb_path)


def build_context(
    db: DatabaseManager,
    config: CollectorConfig | None = None,
    *,
    device_service: DeviceService | None = None,
    settings: GuiSettings | None = None,
) -> AppContext:
    """构建服务容器；adb 缺失时降级为「设备页只提示原因」，其它功能照常可用。"""
    base = config or CollectorConfig.from_env()
    error = ""
    if device_service is None:
        try:
            device_service = DeviceService.from_config(base)
        except CollectorError as exc:
            device_service = None
            error = str(exc)

    collect_service: CollectService | None = None
    collect_error = ""
    try:
        if device_service is not None:
            collect_service = CollectService(db, base, client=device_service.client)
        else:
            collect_service = CollectService(db, base)
    except CollectorError as exc:
        collect_service = None
        collect_error = str(exc)

    execution_service = (
        TestExecutionService.from_context(db, collect_service, base) if collect_service else None
    )
    monitor_service = MonitorService(db, device_service) if device_service is not None else None
    trace_service = TraceCollectionService(db, collect_service=collect_service)
    return AppContext(
        db=db,
        config=base,
        project_service=ProjectService(db),
        query_service=QueryService(db),
        point_service=PointTemplateService(db),
        map_service=MapService(db),
        indoor_calibration_service=IndoorCalibrationService(db),
        indoor_heatmap_service=IndoorHeatmapService(db),
        heatmap_scan_service=HeatmapScanService(db),
        maintenance_service=MaintenanceService(db),
        archive_service=ProjectArchiveService(db),
        device_service=device_service,
        device_error=error,
        collect_service=collect_service,
        collect_error=collect_error,
        execution_service=execution_service,
        monitor_service=monitor_service,
        analysis_service=AnalysisService(db),
        trace_service=trace_service,
        settings=settings or GuiSettings(),
    )
