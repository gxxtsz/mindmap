"""页面、附件和网页链接的共享矢量图形，供节点、路径栏及导出使用。"""

from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF
from PySide6.QtGui import QColor, QPainter
from PySide6.QtSvg import QSvgRenderer

_PAGE_ICON_BODIES = {
    "attachment": '<path d="m8 13 6-6a2.2 2.2 0 0 1 3.1 3.1l-7 7a3.8 3.8 0 0 1-5.4-5.4l7.7-7.7a5.2 5.2 0 0 1 7.4 7.4l-7.7 7.7"/>',
    "main": '<path d="m3 10 9-7 9 7M5 9v12h14V9M9 21v-8h6v8"/>',
    "detail": '<circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10h.01"/>',
    "markdown": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6M8 17v-6l4 4 4-4v6"/>',
    "extension": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 17h7m-3.5-3.5v7"/>',
    "graph": '<circle cx="5" cy="12" r="2.5"/><circle cx="18" cy="5" r="2.5"/><circle cx="18" cy="19" r="2.5"/><path d="m7.3 10.7 8.4-4.4m-8.4 7 8.4 4.4M18 7.5v9"/>',
    "hyperlink": '<path d="M14 3h7v7m0-7-9 9m-2-8H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-5"/>',
    "reference": (
        '<path d="M10 13a4 4 0 0 0 6 .4l4-4a4 4 0 0 0-5.7-5.7l-2 2"/>'
        '<path d="M14 11a4 4 0 0 0-6-.4l-4 4a4 4 0 0 0 5.7 5.7l2-2"/>'
    ),
    "submap": (
        '<rect x="9" y="2" width="6" height="6" rx="1"/>'
        '<rect x="2" y="16" width="6" height="6" rx="1"/>'
        '<rect x="16" y="16" width="6" height="6" rx="1"/>'
        '<path d="M12 8v4M5 16v-4h14v4"/>'
    ),
}


def page_icon_body(kind: str) -> str:
    """取得页面图标的 SVG 图形体，供共享 UI 的多状态图标工厂复用。

    kind 接受 main、detail、submap、reference、markdown、extension、graph、attachment 和 hyperlink。
    返回值使用 24×24 坐标，调用方负责 SVG 外壳、颜色、两单位描边及圆角端点。未知类别抛出 ValueError，
    不把数据错误静默显示成另一种页面。本接口不创建 Qt 对象或读取文档。
    """
    try:
        return _PAGE_ICON_BODIES[kind]
    except KeyError:
        raise ValueError(f"页面图标类别不存在：{kind}") from None


@lru_cache(maxsize=128)
def _renderer(kind: str, color: str) -> QSvgRenderer:
    """缓存只读的静态 SVG，避免每个节点或每一帧重新解析相同图形。"""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round">{page_icon_body(kind)}</svg>'
    )
    return QSvgRenderer(QByteArray(svg.encode("utf-8")))


def paint_page_icon(painter: QPainter, kind: str, rect: QRectF, color: QColor | str) -> None:
    """在给定局部矩形绘制页面图标，供画布、拖动影像及矢量导出共用。

    rect 是图形本身的区域，不包含按钮命中留白；颜色由调用方根据节点背景
    或界面色板决定。此接口在 Qt GUI 线程调用，保留画笔状态，不修改文档，
    使用矢量渲染以适配高 DPI、SVG 和 PDF，不引入交互组件或上层依赖。
    """
    painter.save()
    try:
        _renderer(kind, QColor(color).name()).render(painter, rect)
    finally:
        painter.restore()
