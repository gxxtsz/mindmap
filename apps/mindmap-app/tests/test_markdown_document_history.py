"""以用户可见的工具栏、菜单、快捷键和分屏点击验证文档的输入边界。"""

import json

import pytest
from mindmap_core.formats import load_directory
from PySide6.QtCore import QPoint, Qt

from .markdown_helpers import insert, opened, script
from .markdown_helpers import window as window


def header(window, view):
    group, _ = window.host.editor.find_token(view.id)
    toolbar = group.cornerWidget()
    return [toolbar.widgetForAction(action) for action in toolbar.actions()]


def test_mixed_history_controls_stop_at_document_boundary(window, qtbot):
    """快捷键撤销后可用顶部重做，再从菜单撤销到头，导图仍有该文档。"""
    view = window.documents.active
    key = view.engine.root_id
    view.pages.open_page(key, "markdown", create=True)
    page = opened(qtbot, window, view)
    undo, redo = header(window, view)
    menu = window.main_menu()
    edit = next(action.menu() for action in menu.actions() if action.text() == "编辑")
    menu_undo, menu_redo = [a for a in edit.actions() if not a.isSeparator()][:2]

    def check(content, can_undo, can_redo):
        qtbot.waitUntil(lambda: script(qtbot, page, "document.querySelector('.ProseMirror').textContent") == content)
        qtbot.waitUntil(lambda: (undo.isEnabled(), redo.isEnabled(), menu_undo.isEnabled(), menu_redo.isEnabled())
                        == (can_undo, can_redo) * 2, timeout=2500)

    insert(qtbot, page, "a")
    qtbot.wait(600)
    insert(qtbot, page, "b")
    check("ab", True, False)
    assert view.document.save()
    proxy = page.web.focusProxy()
    qtbot.keyClick(proxy, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    check("a", True, True)
    qtbot.mouseClick(redo, Qt.MouseButton.LeftButton)
    check("ab", True, False)
    menu_undo.trigger()
    check("a", True, True)
    qtbot.mouseClick(undo, Qt.MouseButton.LeftButton)
    check("", False, True)
    qtbot.keyClick(proxy, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    check("", False, True)
    menu_redo.trigger()
    check("a", True, True)
    qtbot.keyClick(proxy, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    check("ab", True, False)
    window.application._set_read_only(True)
    check("ab", False, False)
    window.application._set_read_only(False)
    check("ab", True, False)
    assert view.document.save()
    assert load_directory(view.document.path).root.extension_pages["markdown"]["data"]["source"].strip() == "ab"
    view.pages.close_page()
    assert header(window, view)[0].defaultAction() == view.canvas.action("undo")
    view.pages.open_markdown(key)
    page = opened(qtbot, window, view)
    undo, redo = header(window, view)
    check("ab", False, False)
    menu.deleteLater()


@pytest.mark.parametrize("hold", [0, 110])
def test_first_click_in_other_split_places_cursor_without_moving_text(window, qtbot, hold):
    """向窗口分派点击，覆盖 Qt 切换分屏和网页切换读写权限的先后顺序。"""
    left = window.documents.active
    root = left.engine.root_id
    left.engine.set_markdown_document(root, {"source": "first\n\nsecond\n\nthird\n", "images": []})
    left.pages.open_markdown(root)
    a = opened(qtbot, window, left)
    assert left.duplicate()
    right = window.documents.active
    b = opened(qtbot, window, right)
    window.host.editor.split_token(right.id, Qt.Orientation.Horizontal)
    window.documents.activate_view(right.id)
    qtbot.waitUntil(lambda: a.isVisible() and b.editable and not a.editable)
    measure = """(() => {
        const box = document.querySelectorAll('.ProseMirror p')[1].getBoundingClientRect()
        return JSON.stringify([box.left + 1, box.y + box.height / 2])
    })()"""
    for view, page, other, letter, expected in (
        (left, a, b, Qt.Key.Key_X, "xsecond"),
        (right, b, a, Qt.Key.Key_Y, "yxsecond"),
        (left, a, b, Qt.Key.Key_Z, "zyxsecond"),
    ):
        qtbot.waitUntil(lambda: script(qtbot, page, "innerWidth") == page.web.width() and
                        script(qtbot, page, "document.body.classList.contains('standby')"))
        qtbot.waitUntil(lambda: script(qtbot, page, "document.querySelectorAll('.ProseMirror p')[1]?.textContent")
                        == expected[1:])
        x, y = json.loads(script(qtbot, page, measure))
        pos = page.web.mapTo(window, QPoint(round(x), round(y)))
        qtbot.mousePress(window.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
        if hold:
            qtbot.wait(hold)
        qtbot.mouseRelease(window.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
        qtbot.waitUntil(lambda: page.editable and not other.editable)
        qtbot.waitUntil(lambda: script(qtbot, page, "document.querySelector('.ProseMirror').isContentEditable"))
        assert json.loads(script(qtbot, page, measure)) == [x, y]
        qtbot.waitUntil(lambda: script(qtbot, page, "document.activeElement.matches('.ProseMirror')"), timeout=2000)
        assert not header(window, view)[0].isEnabled()
        qtbot.keyClick(window.windowHandle(), letter)
        qtbot.waitUntil(lambda: script(qtbot, page, "document.querySelectorAll('.ProseMirror p')[1].textContent")
                        == expected, timeout=2500)
        assert view.document.save()
        assert expected in load_directory(view.document.path).root.extension_pages["markdown"]["data"]["source"]


def test_edit_history_does_not_cross_tabs_or_replay_old_text(window, qtbot):
    """另一标签修改后旧的重做失效，立即切换标签也要提交手边的输入。"""
    first = window.documents.active
    key = first.engine.root_id
    first.pages.open_page(key, "markdown", create=True)
    a = opened(qtbot, window, first)
    insert(qtbot, a, "旧内容")
    qtbot.keyClick(a.web.focusProxy(), Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: window.action("app.redo").isEnabled())
    assert first.duplicate()
    second = window.documents.active
    b = opened(qtbot, window, second)
    insert(qtbot, b, "新内容")
    window.documents.activate_view(first.id)
    qtbot.waitUntil(lambda: a.editable and not b.editable)
    qtbot.waitUntil(lambda: script(qtbot, a, "document.querySelector('.ProseMirror').textContent") == "新内容")
    assert not any(button.isEnabled() for button in header(window, first))
    assert not window.action("app.redo").isEnabled()
    qtbot.keyClick(a.web.focusProxy(), Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    assert first.document.save()
    assert load_directory(first.document.path).root.extension_pages["markdown"]["data"]["source"].strip() == "新内容"


def test_tab_header_reactivates_mapped_caret(window, qtbot):
    """点击原标签名后，原标签在同步后的文末直接续写，不必再点一次正文。"""
    first = window.documents.active
    first.pages.open_page(first.engine.root_id, "markdown", create=True)
    a = opened(qtbot, window, first)
    insert(qtbot, a, "文末x")
    assert first.duplicate()
    second = window.documents.active
    b = opened(qtbot, window, second)
    qtbot.waitUntil(lambda: script(qtbot, b, "document.activeElement.matches('.ProseMirror')"))
    qtbot.keyClick(b.web.focusProxy(), Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: script(qtbot, b, "getSelection().focusOffset === 0"), timeout=1500)
    qtbot.keyClick(b.web.focusProxy(), Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: b.pending or b.sequence > 0)
    group, index = window.host.editor.find_token(first.id)
    bar = group.tabBar()
    pos = bar.mapTo(window, bar.tabRect(index).center())
    qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
    qtbot.waitUntil(lambda: a.editable and not b.editable)
    qtbot.waitUntil(lambda: script(qtbot, a, "document.activeElement.matches('.ProseMirror')"), timeout=2000)
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_Z)
    qtbot.waitUntil(lambda: a.pending or a.sequence > 0)
    assert first.document.save()
    assert load_directory(first.document.path).root.extension_pages["markdown"]["data"]["source"].strip() == "y文末xz"


def test_split_click_flushes_typing_and_keeps_both_reading_positions(window, qtbot):
    """一个分屏正在写文末，马上单击另一个分屏中段，两个位置都能继续编辑。"""
    left = window.documents.active
    root = left.engine.root_id
    source = "\n\n".join(f"第 {i} 段" for i in range(80))
    left.engine.set_markdown_document(root, {"source": source, "images": []})
    left.pages.open_markdown(root)
    a = opened(qtbot, window, left)
    assert left.duplicate()
    right = window.documents.active
    b = opened(qtbot, window, right)
    window.host.editor.split_token(right.id, Qt.Orientation.Horizontal)
    window.documents.activate_view(right.id)
    qtbot.waitUntil(lambda: a.isVisible() and b.editable and not a.editable)
    for page in (a, b):
        qtbot.waitUntil(lambda: script(qtbot, page, "innerWidth") == page.web.width())
    script(qtbot, a, "document.querySelectorAll('.ProseMirror p')[25].scrollIntoView({block:'center'})")
    qtbot.keyClick(b.web.focusProxy(), Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: 0 < a.scroll < b.scroll)
    x, y = json.loads(script(qtbot, a, """(() => {
        const box = document.querySelectorAll('.ProseMirror p')[25].getBoundingClientRect()
        return JSON.stringify([box.right - 2, box.top + box.height / 2])
    })()"""))
    left_scroll, right_scroll = a.scroll, b.scroll
    pos = a.web.mapTo(window, QPoint(round(x), round(y)))
    qtbot.keyClick(b.web.focusProxy(), Qt.Key.Key_X)
    qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
    qtbot.waitUntil(lambda: a.editable and script(qtbot, a, "document.activeElement.matches('.ProseMirror')"))
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: script(qtbot, a, "document.querySelectorAll('.ProseMirror p')[25].textContent") == "第 25 段y",
                    timeout=2500)
    assert left.document.save()
    saved = load_directory(left.document.path).root.extension_pages["markdown"]["data"]["source"]
    assert saved.rstrip() == source.replace("第 25 段", "第 25 段y") + "x"
    assert (a.scroll, b.scroll) == (left_scroll, right_scroll)
