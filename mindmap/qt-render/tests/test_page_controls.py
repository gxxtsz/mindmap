"""内嵌页面入口的内容隔离、测量缓存和实际静态绘制回归。"""

from dataclasses import replace

import pytest
from mindmap_core import MindMapEngine, Theme
from mindmap_qt_render import VisualFactory, page_icon_body
from PySide6.QtCore import QBuffer, QIODevice, QRectF
from PySide6.QtGui import QColor, QImage, QPainter


@pytest.mark.parametrize("kinds,extra", [((), 0), (("detail",), 40), (("submap",), 40),
                                         (("detail", "submap"), 74), (("hyperlink",), 40),
                                         (("detail", "submap", "hyperlink"), 108)])
@pytest.mark.parametrize("decorated", [False, True])
def test_page_strip_reserves_space_without_squeezing_content(qapp, kinds, extra, decorated):
    """检查真实文字、图片和标签边界，页面入口和网页链接各占独立宽度。"""
    engine = MindMapEngine()
    key = engine.add_child(engine.root_id, "编译原理、链接与运行时" * 4)
    engine.update_node(key, style={"width": 120}, note="备注")
    if decorated:
        image = QImage(90, 40, QImage.Format.Format_ARGB32)
        image.fill(QColor("#c98a39"))
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        assert image.save(buffer, "PNG")
        engine.attach_image(key, bytes(buffer.data()))
        engine.update_node(key, tags=["标签一", "标签二", "长标签三"])
    document = engine.document
    node = document.nodes[key]
    factory = VisualFactory()
    base = factory.visual(node, document.theme, document)
    with_pages = replace(node, detail_page_id="详情" if "detail" in kinds else None,
                         submap_id="子导图" if "submap" in kinds else None,
                         hyperlink="https://example.com" if "hyperlink" in kinds else "")
    visual = factory.visual(with_pages, document.theme, document)
    assert visual.width == base.width + extra
    assert visual.text.textWidth() == base.text.textWidth()
    assert visual.image_rect == base.image_rect and visual.tags == base.tags
    assert visual.page_kinds == kinds
    content = [QRectF(visual.text_position.x(), visual.text_position.y(),
                     visual.text.size().width(), visual.text.size().height()),
               *(rect for _, rect in visual.tags)]
    if visual.image:
        content.append(visual.image_rect)
    rects = [visual.page_control_rect(kind) for kind in visual.page_kinds]
    for rect in rects:
        assert rect.width() == rect.height() == 32
        assert QRectF(0, 0, visual.width, visual.height).contains(rect)
        assert all(not rect.intersects(bounds) for bounds in content)
    if rects:
        assert rects[-1].right() == visual.width - 14
        assert visual.height >= 36
    for first, second in zip(rects, rects[1:]):
        assert first.right() + 2 == second.left()
    assert visual.page_control_rect("main").isEmpty()
    # 具体 ID 和网址不影响测量缓存，删除入口后则准确恢复原视觉。
    other_pages = replace(with_pages, detail_page_id="另一详情" if "detail" in kinds else None,
                          submap_id="另一子导图" if "submap" in kinds else None,
                          hyperlink="https://example.org/another" if "hyperlink" in kinds else "")
    assert factory.visual(other_pages, document.theme, document) is visual
    assert factory.visual(node, document.theme, document) is base


@pytest.mark.parametrize("theme", [Theme(), Theme.dark()])
@pytest.mark.parametrize("is_root,custom", [(False, False), (True, False), (False, True)])
def test_page_icons_stay_visible_and_can_be_disabled_independently(qapp, theme, is_root, custom):
    """以实际像素确认静态图标可见，关闭折叠标记不会隐藏内嵌页面图标。"""
    engine = MindMapEngine()
    document = engine.document
    node = replace(document.root, detail_page_id="详情", submap_id="子导图", text="短",
                   hyperlink="https://example.com",
                   style={"font_size": 7, **({"background": "#3478d5", "text_color": "#ffffff"}
                                             if custom else {})})
    visual = VisualFactory().visual(node, theme, document, is_root=is_root)
    expected = visual.text_color if is_root or custom else QColor(theme.accent)
    assert visual.page_icon_color == expected
    assert visual.height == 36

    def painted(enabled):
        image = QImage(int(visual.width + 1), int(visual.height + 1), QImage.Format.Format_ARGB32)
        image.fill(visual.background)
        painter = QPainter(image)
        visual.paint(painter, node, controls=False, page_controls=enabled)
        painter.end()
        return image

    with_icons, without_icons = painted(True), painted(False)
    for kind in visual.page_kinds:
        rect = visual.page_control_rect(kind).adjusted(8, 8, -8, -8).toAlignedRect()
        assert with_icons.copy(rect) != without_icons.copy(rect)
    assert visual.text_position.y() >= 8


@pytest.mark.parametrize("width", [24.0, 96.0])
def test_image_hyperlink_and_attachment_stay_inside_unscaled_image_bounds(qapp, width):
    """验证纯图片的附件与链接同时可见，包括宽度不足以容纳两个常规按钮时。"""
    engine = MindMapEngine()
    source = QImage(48, 32, QImage.Format.Format_RGB32)
    source.fill(QColor("#f5ae45"))
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert source.save(buffer, "PNG")
    key = engine.add_image_child(engine.root_id, bytes(buffer.data()), width=width)
    engine.set_node_attachment(key, ("说明.txt", b"attachment"))
    document = engine.document
    node = document.nodes[key]
    factory = VisualFactory()
    attachment_only = factory.visual(node, document.theme, document)
    linked = replace(node, hyperlink="https://example.com")
    visual = factory.visual(linked, document.theme, document)
    assert visual.page_kinds == ("hyperlink", "attachment")
    assert visual.image_rect == attachment_only.image_rect
    assert (visual.width, visual.height) == (attachment_only.width, attachment_only.height)
    link_rect, file_rect = (visual.page_control_rect(kind) for kind in visual.page_kinds)
    assert all(visual.image_rect.contains(rect) for rect in (link_rect, file_rect))
    assert not link_rect.intersects(file_rect)

    rendered = QImage(int(visual.width), int(visual.height), QImage.Format.Format_RGB32)
    painter = QPainter(rendered)
    visual.paint(painter, linked)
    painter.end()
    original = source.scaled(rendered.size())
    for rect in (link_rect, file_rect):
        center = rect.center().toPoint()
        assert rendered.pixelColor(center) != original.pixelColor(center)


def test_shared_page_icon_rejects_unknown_type():
    """非法类别不应被静默画成另一种页面。"""
    with pytest.raises(ValueError, match="页面图标类别不存在"):
        page_icon_body("不存在")
