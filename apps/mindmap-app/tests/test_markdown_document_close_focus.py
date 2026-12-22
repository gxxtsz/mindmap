"""通过实际标签关闭按钮和窗口按键验证焦点交接。"""

import pytest
from mindmap_core.formats import load_directory
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QTabBar

from .markdown_helpers import insert, opened, script
from .markdown_helpers import window as window


def _close_button(window, view):
    group, index = window.host.editor.find_token(view.id)
    return group.tabBar().tabButton(index, QTabBar.ButtonPosition.RightSide)


def _click_close(qtbot, window, view):
    button = _close_button(window, view)
    qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton,
                     pos=button.mapTo(window, button.rect().center()))


@pytest.mark.parametrize("method", ["mouse", "keyboard", "split"])
def test_close_active_tab_continues_typing_in_same_group(window, qtbot, tmp_path, method):
    """关闭活动标签后，直接按键应写入原分屏剩余正文，空文档同样适用。"""
    if method == "split":
        assert window.new_document(tmp_path / "右侧导图")
        window.host.editor.split_token(window.documents.active.id, Qt.Orientation.Horizontal)
    first = window.documents.active
    first.pages.open_page(first.engine.root_id, "markdown", create=True)
    a = opened(qtbot, window, first)
    if method != "split":
        insert(qtbot, a, "已有内容")
    assert window.new_document(tmp_path / "待关闭")
    second = window.documents.active
    second.pages.open_page(second.engine.root_id, "markdown", create=True)
    b = opened(qtbot, window, second)
    qtbot.waitUntil(lambda: script(qtbot, b, "document.activeElement.matches('.ProseMirror')"))
    refreshes = []
    window.manager.layout_changed.connect(lambda: refreshes.append(True))
    if method == "keyboard":
        _close_button(window, second).setFocus()
        qtbot.keyClick(window.windowHandle(), Qt.Key.Key_Space)
    else:
        _click_close(qtbot, window, second)
    assert window.documents.active is first
    assert len(refreshes) <= 1
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
    expected = "x" if method == "split" else "已有内容x"
    qtbot.waitUntil(lambda: script(qtbot, a, "document.querySelector('.ProseMirror').textContent") == expected,
                    timeout=2500)
    assert first.document.save()
    saved = load_directory(first.document.path).root.extension_pages["markdown"]["data"]["source"]
    assert saved.strip() == expected


def test_closing_active_tab_preserves_log_focus(window, qtbot):
    """查看操作日志时关闭活动标签，剩余文档恢复编辑权但不抢日志焦点。"""
    first = window.documents.active
    first.pages.open_page(first.engine.root_id, "markdown", create=True)
    a = opened(qtbot, window, first)
    assert first.duplicate()
    second = window.documents.active
    opened(qtbot, window, second)
    log = window.operation_log.list_view
    log.setFocus()
    qtbot.waitUntil(log.hasFocus)
    _click_close(qtbot, window, second)
    assert window.documents.active is first and a.editable
    assert script(qtbot, a, "document.querySelector('.ProseMirror').isContentEditable")
    assert log.hasFocus()


def test_cancelled_and_background_close_keep_typing_target(window, qtbot, monkeypatch):
    """取消关闭或关闭相邻分屏，正在编辑的正文应继续接收按键。"""
    first = window.documents.active
    assert first.duplicate()
    second = window.documents.active
    window.host.editor.split_token(second.id, Qt.Orientation.Horizontal)
    second.pages.open_page(second.engine.root_id, "markdown", create=True)
    b = opened(qtbot, window, second)
    qtbot.waitUntil(lambda: script(qtbot, b, "document.activeElement.matches('.ProseMirror')"))
    with monkeypatch.context() as guard:
        guard.setattr(window.manager, "close_guard", lambda ids: False)
        _click_close(qtbot, window, second)
    assert window.documents.active is second
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
    _click_close(qtbot, window, first)
    assert first.id not in window.documents.views
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_Y)
    assert second.document.save()
    saved = load_directory(second.document.path).root.extension_pages["markdown"]["data"]["source"]
    assert saved.strip() == "xy"
