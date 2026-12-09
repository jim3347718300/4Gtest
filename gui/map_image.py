"""平面图位图化：图片交给 Qt，PDF 交给 pypdfium2，统一输出 PNG 字节。

* 位图读取用 ``QImageReader`` 并开启 ``setAutoTransform``，手机拍的图纸能自动转正；
* PDF 用 pypdfium2 渲染到内存 → QImage → PNG，全过程不落临时文件；
* 长边统一压到 ``MAX_MAP_EDGE``，避免把几十 MB 的原图塞进数据库；
* 没装 pypdfium2 时 ``PDF_AVAILABLE = False``，界面禁用 PDF 并给出安装提示，不影响图片导入。

DXF/DWG 第一版不渲染，直接返回可执行的替代方案提示（另存 PDF/PNG）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import QBuffer, QIODevice, QSize, Qt
from PyQt5.QtGui import QImage, QImageReader

MAX_MAP_EDGE = 4096
# PDF 的 1 单位 = 1/72 英寸；缩放上限避免超大图纸直接把内存打满
MAX_PDF_SCALE = 6.0

RASTER_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff")
PDF_SUFFIXES = (".pdf",)
CAD_SUFFIXES = (".dxf", ".dwg")

CAD_HINT = "第一版暂不支持直接导入 DXF/DWG：请在 CAD 中「另存为」PDF 或 PNG 后再导入。"
PDF_HINT = (
    "PDF 渲染需要 pypdfium2：请执行 python -m pip install -r requirements.txt"
    "（或放入 tools/wheels 离线安装）"
)

FILE_DIALOG_FILTER = (
    "平面图 (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.pdf);;"
    "图片 (*.png *.jpg *.jpeg *.bmp *.tif *.tiff);;"
    "PDF (*.pdf);;"
    "所有文件 (*)"
)

try:  # pragma: no cover - 环境相关
    import pypdfium2 as _pdfium
except ImportError:  # pragma: no cover - 未安装依赖时降级
    _pdfium = None

PDF_AVAILABLE = _pdfium is not None


class MapImageError(ValueError):
    """平面图读取/渲染失败（提示语可直接展示）。"""


class MapFormatError(MapImageError):
    """格式不支持或数据损坏。"""


@dataclass(frozen=True)
class MapRaster:
    """渲染结果：PNG 字节 + 尺寸 + 来源信息（直接交给 MapService 入库）。"""

    data: bytes
    width: int
    height: int
    source_format: str
    source_page: int = 1
    page_count: int = 1
    original_name: str = ""

    def summary(self) -> str:
        pages = f"第 {self.source_page}/{self.page_count} 页·" if self.page_count > 1 else ""
        return f"{pages}{self.width}×{self.height}，{len(self.data) / 1024:.0f} KB"


# ---------------------------------------------------------------------------
# 格式判断
# ---------------------------------------------------------------------------
def suffix_of(path: str | Path) -> str:
    return Path(path).suffix.lower()


def is_cad_path(path: str | Path) -> bool:
    return suffix_of(path) in CAD_SUFFIXES


def is_pdf_path(path: str | Path) -> bool:
    return suffix_of(path) in PDF_SUFFIXES


def supported_path(path: str | Path) -> bool:
    return suffix_of(path) in RASTER_SUFFIXES + PDF_SUFFIXES


def _source_format(suffix: str) -> str:
    if suffix in (".jpg", ".jpeg"):
        return "jpeg"
    if suffix in (".tif", ".tiff"):
        return "tiff"
    return suffix.lstrip(".")


# ---------------------------------------------------------------------------
# 图片
# ---------------------------------------------------------------------------
def _fit_size(width: int, height: int, max_edge: int) -> QSize | None:
    longest = max(int(width), int(height))
    if longest <= max_edge or longest <= 0:
        return None
    scale = max_edge / longest
    return QSize(max(1, round(width * scale)), max(1, round(height * scale)))


def _read_raster(file: Path, max_edge: int) -> QImage:
    reader = QImageReader(str(file))
    reader.setAutoTransform(True)  # 按 EXIF 方向自动转正
    size = reader.size()
    if size.isValid():
        target = _fit_size(size.width(), size.height(), max_edge)
        if target is not None:
            reader.setScaledSize(target)
    image = reader.read()
    if image.isNull():
        raise MapImageError(
            f"图片读取失败：{file.name} -> {reader.errorString() or '未知错误'}"
        )
    target = _fit_size(image.width(), image.height(), max_edge)
    if target is not None:
        image = image.scaled(target, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return image


def _image_to_png(image: QImage) -> bytes:
    buffer = QBuffer()
    if not buffer.open(QIODevice.WriteOnly):
        raise MapImageError("无法创建内存缓冲区来编码 PNG")
    try:
        if not image.save(buffer, "PNG"):
            raise MapImageError("平面图编码 PNG 失败")
        return bytes(buffer.data())
    finally:
        buffer.close()


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def _open_pdf(file: Path):
    if _pdfium is None:
        raise MapImageError(PDF_HINT)
    try:
        return _pdfium.PdfDocument(str(file))
    except Exception as exc:  # pypdfium2 抛的是 PdfiumError
        raise MapImageError(f"PDF 打开失败：{file.name} -> {exc}") from exc


def pdf_page_count(path: str | Path) -> int:
    file = Path(path)
    if not file.is_file():
        raise MapImageError(f"PDF 文件不存在：{file}")
    document = _open_pdf(file)
    try:
        return int(len(document))
    finally:
        document.close()


def _bitmap_to_image(bitmap) -> QImage:
    """FPDFBitmap 格式码：1=Gray 2=BGR 3=BGRx 4=BGRA（对应 Qt 的像素格式）。"""
    pixel_format = int(bitmap.format)
    mapping = {
        1: QImage.Format_Grayscale8,
        2: QImage.Format_BGR888,
        3: QImage.Format_ARGB32,
        4: QImage.Format_ARGB32,
    }
    image_format = mapping.get(pixel_format)
    if image_format is None:
        raise MapImageError(f"PDF 渲染结果的像素格式不支持：{pixel_format}")
    buffer = bytes(bitmap.buffer)  # 复制一份，QImage 不依赖 pdfium 的内存生命周期
    image = QImage(
        buffer, int(bitmap.width), int(bitmap.height), int(bitmap.stride), image_format
    )
    if image.isNull():
        raise MapImageError("PDF 渲染结果为空")
    return image.copy()


def _rasterize_pdf(file: Path, page: int, max_edge: int) -> tuple[QImage, int, int]:
    document = _open_pdf(file)
    try:
        total = int(len(document))
        if total < 1:
            raise MapImageError(f"PDF 没有页面：{file.name}")
        if not 1 <= int(page) <= total:
            raise MapFormatError(f"PDF 页码超出范围：第 {page} 页（共 {total} 页）")
        pdf_page = document[int(page) - 1]
        try:
            width_pt, height_pt = pdf_page.get_size()
            if not width_pt or not height_pt:
                raise MapImageError("PDF 页面尺寸异常")
            scale = min(max_edge / max(width_pt, height_pt), MAX_PDF_SCALE)
            if scale <= 0:
                scale = 1.0
            bitmap = pdf_page.render(scale=scale)
            try:
                image = _bitmap_to_image(bitmap)
            finally:
                bitmap.close()
        finally:
            pdf_page.close()
    finally:
        document.close()
    return image, int(page), total


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def rasterize(
    path: str | Path,
    *,
    page: int = 1,
    max_edge: int = MAX_MAP_EDGE,
) -> MapRaster:
    """把图片 / PDF 转成入库用的 PNG 字节（不写临时文件）。"""
    file = Path(path).expanduser()
    if not file.is_file():
        raise MapImageError(f"平面图文件不存在：{file}")
    suffix = file.suffix.lower()
    if suffix in CAD_SUFFIXES:
        raise MapFormatError(CAD_HINT)
    if suffix in PDF_SUFFIXES:
        image, source_page, page_count = _rasterize_pdf(file, page, max_edge)
    elif suffix in RASTER_SUFFIXES:
        image = _read_raster(file, max_edge)
        source_page, page_count = 1, 1
    else:
        raise MapFormatError(
            f"不支持的平面图格式：{suffix or '未知'}（支持 PNG/JPG/BMP/TIFF/PDF）"
        )
    png = _image_to_png(image.convertToFormat(QImage.Format_RGB32))
    return MapRaster(
        data=png,
        width=int(image.width()),
        height=int(image.height()),
        source_format=_source_format(suffix),
        source_page=source_page,
        page_count=page_count,
        original_name=file.name,
    )


def qimage_from_bytes(data: bytes) -> QImage:
    """把库里取出的位图字节还原成 QImage（PNG/JPEG 均可）。"""
    image = QImage()
    if not image.loadFromData(bytes(data)):
        raise MapImageError("平面图数据无法解码（可能已损坏）")
    return image


