"""PyInstaller 打包入口。

默认只启动 GUI；在 windowed 模式下把未捕获的启动异常写入
``logs/gui_start_error.log``，避免用户只看到程序闪退而没有诊断信息。

诊断模式（不打开主窗口）：
    4Gtest.exe --selftest
会在临时目录创建空库，验证 schema、CSV/PDF 导出、PDFium 渲染、
工程包导出/导入，以及随包 adb/APK 是否可定位，结果写入
``logs/selftest.log``（可用 FG_SELFTEST_LOG 指定路径）。
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path


def _write_startup_error(exc: BaseException) -> Path | None:
    try:
        from app_paths import data_dir

        log_dir = data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        target = log_dir / "gui_start_error.log"
        details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        target.write_text(details, encoding="utf-8")
        return target
    except Exception:
        return None


def _show_startup_error(target: Path | None) -> None:
    try:
        from PyQt5.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or QApplication(sys.argv)
        message = "4Gtest 启动失败，请查看 logs\\gui_start_error.log。"
        if target is not None:
            message += f"\n\n日志：{target}"
        QMessageBox.critical(None, "4Gtest 启动失败", message)
        del app
    except Exception:
        return


def _selftest() -> int:
    """在冻结环境中跑一组关键功能自检，返回 0 表示全部通过。"""
    import tempfile

    from PyQt5.QtWidgets import QApplication

    from app_paths import data_dir

    log_path = Path(
        os.environ.get("FG_SELFTEST_LOG") or (data_dir() / "logs" / "selftest.log")
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    ok = True

    def check(name: str, func):
        nonlocal ok
        try:
            detail = func()
            lines.append(f"[PASS] {name}" + (f"：{detail}" if detail else ""))
            return True
        except Exception as exc:
            ok = False
            lines.append(f"[FAIL] {name}：{type(exc).__name__}: {exc}")
            lines.append(traceback.format_exc())
            return False

    try:
        app = QApplication.instance() or QApplication(["4Gtest-selftest"])
        check("Qt 平台插件", lambda: QApplication.platformName())

        import pypdfium2
        from collector.adb_locator import resolve_adb_path
        from collector.apk_probe import find_local_apk
        from collector.config import CollectorConfig
        from db.database import SCHEMA_VERSION, DatabaseManager
        from db.models import Project, SamplePoint
        from gui.exporters import export_summary_csv, write_pdf_report
        from services.project_archive_service import ProjectArchiveService
        from services.project_service import ProjectService
        from services.query_service import QueryService

        with tempfile.TemporaryDirectory(prefix="4gtest-selftest-") as work_text:
            work = Path(work_text)

            def database_check():
                db = DatabaseManager(work / "survey_data.db").init()
                try:
                    version = db.schema_version
                    if version != SCHEMA_VERSION:
                        raise AssertionError(f"schema {version} != {SCHEMA_VERSION}")
                    project_service = ProjectService(db)
                    project_id = project_service.create_project(
                        Project(project_no="SELFTEST-001", site_name="自检站点")
                    )
                    project_service.add_points(
                        project_id, [SamplePoint(floor="1F", point_name="P1")]
                    )
                    points = QueryService(db).point_list(project_id)
                    if len(points) != 1:
                        raise AssertionError(f"点位数量 {len(points)} != 1")
                    export_summary_csv(work / "summary.csv", points)
                    archive = ProjectArchiveService(db, root_dir=work)
                    package = archive.export_project(project_id, work / "selftest.4gproj")
                    if not package.path.is_file():
                        raise AssertionError("工程包未生成")
                    info = archive.inspect_package(package.path)
                    if info.project_no != "SELFTEST-001":
                        raise AssertionError(f"工程包编号异常：{info.project_no}")
                    imported = archive.import_project(package.path)
                    if imported.project_id == project_id:
                        raise AssertionError("导入工程复用了原主键")
                    return f"schema v{version}，工程包 {package.path.stat().st_size} B"
                finally:
                    db.close_all()

            check("数据库/工程包/CSV", database_check)
            def pdf_check():
                csv_path = work / "summary.csv"
                if not csv_path.is_file() or csv_path.stat().st_size == 0:
                    raise AssertionError("CSV 未生成或为空")
                pdf_path = work / "report.pdf"
                html = (
                    "<html><body><h1>4Gtest 自检报告</h1>"
                    "<p>中文 PDF 渲染测试</p></body></html>"
                )
                write_pdf_report(pdf_path, html)
                if not pdf_path.is_file() or pdf_path.stat().st_size == 0:
                    raise AssertionError("PDF 未生成或为空")
                document = pypdfium2.PdfDocument(str(pdf_path))
                try:
                    if len(document) < 1:
                        raise AssertionError("PDF 页数为 0")
                    page = document[0]
                    try:
                        bitmap = page.render(scale=1)
                        try:
                            width, height = bitmap.width, bitmap.height
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
                    return f"PDF {pdf_path.stat().st_size} B，PDFium {width}×{height}"
                finally:
                    document.close()

            check("PDF 导出/PDFium 渲染", pdf_check)

            def adb_check():
                config = CollectorConfig.from_env()
                adb = resolve_adb_path(config)
                if not adb.is_file():
                    raise AssertionError(f"adb 不存在：{adb}")
                apk = find_local_apk(config.local_apk_dir)
                if apk is None or not apk.is_file():
                    raise AssertionError(f"APK 不存在：{config.local_apk_dir}")
                if apk.name != "cellprobe-1.4.0.apk":
                    raise AssertionError(f"APK 版本异常：{apk.name}")
                return f"adb={adb.name}，apk={apk.name}"

            check("adb/APK 随包资源", adb_check)

        del app
        return 0 if ok else 1
    except Exception:
        ok = False
        lines.append(traceback.format_exc())
        return 1
    finally:
        lines.append("RESULT: " + ("PASS" if ok else "FAIL"))
        log_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    if "--selftest" in sys.argv:
        return _selftest()
    try:
        from gui.app import run

        return run()
    except Exception as exc:  # pragma: no cover - 仅在冻结环境启动失败时执行
        target = _write_startup_error(exc)
        _show_startup_error(target)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
