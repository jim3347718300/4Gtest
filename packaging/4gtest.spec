# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir 打包脚本（Windows x64）。

构建命令（在项目根目录执行）：
    python -m PyInstaller --noconfirm --clean packaging\\4gtest.spec

产物：
    dist\\4Gtest\\4Gtest.exe
    dist\\4Gtest\\_internal\\   （Python 运行时、Qt、PDFium、adb、APK、schema）

设计约定：
* onedir 而非 onefile：启动快，便于安装器增量覆盖，也方便现场替换 APK/adb；
* 只读资源放 ``_internal``（资源目录）；数据库/日志/照片由程序写到 exe 旁边；
* 不打包 survey_data.db、logs、photos、gui.ini、测试和 .bat；
* APK 只带当前发布版（1.4.0），避免“按修改时间取最新”误选旧版本。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs


ROOT = Path(SPECPATH).resolve().parent
PACKAGING = ROOT / "packaging"
APP_NAME = "4Gtest"
APK_NAME = "cellprobe-1.4.0.apk"


def require(path: Path) -> str:
    if not path.exists():
        raise SystemExit(f"打包所需文件不存在：{path}")
    return str(path)


datas = [
    (require(ROOT / "db" / "schema.sql"), "db"),
    (require(ROOT / "tools" / "platform-tools"), "tools/platform-tools"),
    (require(ROOT / "apk" / APK_NAME), "apk"),
    (require(PACKAGING / "EULA.txt"), "docs"),
    (require(PACKAGING / "README-Windows.md"), "docs"),
    (require(PACKAGING / "INNO_CHINESE_LICENSE.txt"), "docs"),
    (require(ROOT / "LICENSE"), "docs"),
    (require(ROOT / "COPYRIGHT"), "docs"),
    (require(ROOT / "THIRD_PARTY_NOTICES.md"), "docs"),
    (require(ROOT / "DISCLAIMER.md"), "docs"),
]

# pypdfium2 的 hooks-contrib 会收集 pdfium.dll 与 version.json；这里再显式
# 指明版本包，避免某些裁剪环境把动态导入的 pypdfium2_raw 判成未使用。
binaries = collect_dynamic_libs("pypdfium2_raw")
datas += collect_data_files("pypdfium2_raw")

a = Analysis(
    [str(PACKAGING / "entrypoint.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=[
        "pypdfium2",
        "pypdfium2_raw",
        "PyQt5.QtPrintSupport",
        "PyQt5.sip",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tests", "tkinter", "pytest", "pydoc"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=str(PACKAGING / "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)
