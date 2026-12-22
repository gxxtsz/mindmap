"""Markdown 文档切页时，只向停靠面板提交最终的布局。"""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy

from .markdown_helpers import opened, script
from .markdown_helpers import window as window


@pytest.mark.parametrize("choose_favorites", [False, True])
def test_closing_copy_restores_sidebar_when_returning_to_canvas(window, qtbot, choose_favorites):
    """关闭副本时短暂解绑侧栏，不能把临时显示的文档大纲变成用户偏好。"""
    view = window.documents.active
    qtbot.waitUntil(view.recent_pages.isVisible)
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    assert view.duplicate()
    copy = window.documents.active
    opened(qtbot, window, copy)
    if choose_favorites:
        window.action("tool:favorites").trigger()
        qtbot.waitUntil(copy.favorites.isVisible)
    changes = QSignalSpy(window.manager.layout_changed)
    assert window.manager.close_document(copy.id)
    assert changes.count() <= 1
    assert window.documents.active is view
    assert page.outline.isVisible() == (not choose_favorites)
    assert view.favorites.isVisible() == choose_favorites
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    assert view.recent_pages.isVisible() == (not choose_favorites)
    assert view.favorites.isVisible() == choose_favorites
    assert not view.panels.outline.isVisible()


@pytest.mark.parametrize("choose_favorites", [False, True])
def test_document_sidebars_refresh_once_per_transition(window, qtbot, choose_favorites):
    """默认恢复最近访问，文档中手选收藏则保留收藏。进出时均只重排一次。"""
    view = window.documents.active
    engine = view.engine
    engine.set_markdown_document(engine.root_id, {"source": "# 项目计划\n\n正文", "images": []})
    qtbot.waitUntil(view.recent_pages.isVisible)
    assert view.panels.properties.isVisible()

    changes = QSignalSpy(window.manager.layout_changed)
    control = view.canvas.node_items[engine.root_id].markdown_control
    canvas = view.canvas.view
    point = canvas.mapFromScene(control.sceneBoundingRect().center())
    qtbot.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=point)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, "document.activeElement.matches('.ProseMirror')"))
    entering = changes.count()
    assert page.outline.isVisible() and not view.recent_pages.isVisible()
    assert not view.panels.properties.isVisible()

    if choose_favorites:
        window.action("tool:favorites").trigger()
        qtbot.waitUntil(view.favorites.isVisible)
    before = changes.count()
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(canvas.hasFocus)
    returning = changes.count() - before
    assert (entering, returning) == (1, 1)
    assert view.panels.properties.isVisible()
    assert view.recent_pages.isVisible() == (not choose_favorites)
    assert view.favorites.isVisible() == choose_favorites
    assert not view.panels.outline.isVisible()
