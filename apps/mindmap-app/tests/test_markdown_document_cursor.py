"""通过真实大纲、编辑工具栏和历史导航检查文档内的编辑位置。"""

from mindmap_core.formats import load_directory
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from .markdown_helpers import click_web_control, opened, script
from .markdown_helpers import window as window

_FOCUSED = "document.activeElement.matches('.ProseMirror')"
_CARET_VISIBLE = """(() => {
    const caret = getSelection().getRangeAt(0).getBoundingClientRect()
    const bar = document.querySelector('.milkdown-top-bar').getBoundingClientRect()
    return caret.height > 0 && caret.top >= bar.bottom && caret.bottom <= innerHeight
})()"""


def open_source(window, qtbot, source):
    view = window.documents.active
    view.engine.set_markdown_document(view.engine.root_id, {"source": source, "images": []})
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: page.outline.topLevelItemCount() == 1)
    return view, page


def saved_source(view):
    assert view.document.save()
    return load_directory(view.document.path).root.extension_pages["markdown"]["data"]["source"]


def test_outline_jump_changes_the_visible_heading(window, qtbot):
    """有旧选区时点大纲再改标题级别，不能修改屏幕外的段落。"""
    source = "# 计划\n\n" + "待办事项。\n\n" * 30 + "## 第二章\n\n" + "正文\n\n" * 20
    view, page = open_source(window, qtbot, source)
    tree = page.outline
    script(qtbot, page, "getSelection().selectAllChildren(document.querySelector('.ProseMirror h1'))")
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().toString() === '计划'"))
    item = tree.topLevelItem(0).child(0)
    qtbot.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualItemRect(item).center())
    qtbot.waitUntil(lambda: page.scroll > 500 and tree.currentItem() is item)
    label = "document.querySelector('.top-bar-heading-label').textContent"
    qtbot.waitUntil(lambda: script(qtbot, page, label) == "标题 2")
    assert page.sequence == 0 and not page.pending
    click_web_control(qtbot, page, ".top-bar-heading-button")
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('.top-bar-heading-option')"))
    click_web_control(qtbot, page, ".top-bar-heading-option:nth-child(4)")
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('.ProseMirror h3')"))
    saved = saved_source(view)
    assert saved.startswith("# 计划\n") and "\n### 第二章\n" in saved
    assert page.scroll > 500


def test_outline_jump_places_keyboard_in_heading(window, qtbot):
    """单击大纲标题后直接键入，焦点应同步到刚刚跳转的目标。"""
    view, page = open_source(window, qtbot, "# 计划\n\n## 第二章")
    tree = page.outline
    item = tree.topLevelItem(0).child(0)
    qtbot.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualItemRect(item).center())
    qtbot.waitUntil(lambda: QApplication.focusWidget() is page.web.focusProxy())
    assert tree.currentItem() is item
    qtbot.keyClick(QApplication.focusWidget(), Qt.Key.Key_X)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    assert saved_source(view).rstrip() == "# 计划\n\n## x第二章"


def test_resume_typing_after_back_navigation(window, qtbot):
    """从长文返回再通过历史进入，焦点、视口与光标都应留在文末。"""
    source = "# 计划\n\n" + "周报正文。\n\n" * 80 + "最后一行"
    view, page = open_source(window, qtbot, source)
    proxy = page.web.focusProxy()
    qtbot.keyClick(proxy, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(proxy, Qt.Key.Key_X)
    qtbot.waitUntil(lambda: page.scroll > 1500)
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    assert not view.pages.active
    view.navigate_page_history(forward=False)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, "scrollY > 1500 && " + _FOCUSED))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    assert saved_source(view).rstrip() == source + "xy"
    assert page.scroll > 1500


def test_reading_position_takes_priority_over_hidden_caret(window, qtbot):
    """只滚动阅读没有移动光标，返回时不要保留屏幕外的选区。"""
    source = "# 计划\n\n" + "周报正文。\n\n" * 100
    view, page = open_source(window, qtbot, source)
    script(qtbot, page, "getSelection().selectAllChildren(document.querySelector('.ProseMirror h1'))")
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().toString() === '计划'"))
    script(qtbot, page, "scrollTo(0, 1800)")
    qtbot.waitUntil(lambda: page.scroll == 1800)
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, "scrollY === 1800 && " + _FOCUSED))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_X)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    saved = saved_source(view)
    assert saved.startswith("# 计划\n") and saved.count("x") == 1
    assert saved.replace("x", "").rstrip() == source.rstrip()
    assert page.scroll > 1500


def test_reopen_narrower_window_shows_saved_caret_before_typing(window, qtbot):
    """窗口变窄导致长段落重新换行，首次输入前应已看到原来编辑的位置。"""
    source = "# 计划\n\n" + "本次验收覆盖编辑器在窗口尺寸变化后重新排版、恢复光标和继续输入的场景。\n\n" * 40 + "结尾"
    view, page = open_source(window, qtbot, source)
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_X)
    qtbot.waitUntil(lambda: page.scroll > 500 and script(qtbot, page, _CARET_VISIBLE))
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    window.resize(790, 680)
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().focusNode?.textContent === '结尾x'"))
    qtbot.waitUntil(lambda: script(qtbot, page, _CARET_VISIBLE))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    assert saved_source(view).rstrip() == source + "xy"


def test_typing_near_top_avoids_sticky_toolbar(window, qtbot):
    """导航至开头后输入，首段光标不能被顶栏挡住，也不能在重开时被误判已滚离。"""
    source = "Intro\n\n# 计划\n\n" + "周报正文。\n\n" * 60
    view, page = open_source(window, qtbot, source)
    proxy = page.web.focusProxy()
    qtbot.keyClick(proxy, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: page.scroll > 1000)
    qtbot.keyClick(proxy, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().focusNode?.textContent === 'Intro'"))
    # 再滚动几行，模拟浏览器将插入点放在原生视口顶端但被固定顶栏盖住的状态。
    script(qtbot, page, "scrollBy(0, getSelection().getRangeAt(0).getBoundingClientRect().top - 5)")
    qtbot.waitUntil(lambda: not script(qtbot, page, _CARET_VISIBLE))
    qtbot.keyClick(proxy, Qt.Key.Key_X)
    first = "document.querySelector('.ProseMirror p').textContent"
    qtbot.waitUntil(lambda: script(qtbot, page, first) == "xIntro")
    qtbot.waitUntil(lambda: script(qtbot, page, _CARET_VISIBLE))
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, _FOCUSED))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    assert saved_source(view).startswith("xyIntro\n")


def test_restore_reversed_selection_without_editing(window, qtbot):
    """只移动选区也能恢复方向，续写时替换正确范围。"""
    view, page = open_source(window, qtbot, "# 计划\n\nabcde")
    script(qtbot, page, """
        const node = document.querySelector('.ProseMirror p').firstChild
        getSelection().setBaseAndExtent(node, 4, node, 1)
    """)
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().toString() === 'bcd'"))
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, """
        getSelection().toString() === 'bcd' &&
        getSelection().anchorOffset === 4 && getSelection().focusOffset === 1
    """))
    assert page.sequence == 0 and not page.pending
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_X)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    assert saved_source(view).rstrip() == "# 计划\n\naxe"


def test_changed_document_discards_old_selection(window, qtbot):
    """另一标签改过文档后，即使旧选区仍在范围内，也不能覆盖新文字。"""
    source = "# 计划\n\n" + "月报正文。\n\n" * 80 + "abcde"
    view, page = open_source(window, qtbot, source)
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: page.scroll > 1500)
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().toString() === 'e'"))
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    changed = source[:-5] + "12345"
    view, page = open_source(window, qtbot, changed)
    qtbot.waitUntil(lambda: script(qtbot, page, "scrollY > 1500 && " + _FOCUSED))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_X)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    saved = saved_source(view).rstrip()
    assert saved.startswith("# 计划\n") and saved.replace("x", "") == changed and saved.count("x") == 1
    assert page.scroll > 1500


def test_resume_typing_in_code_block(window, qtbot):
    """代码块有独立的编辑控件，重开后仍在原行续写。"""
    view, page = open_source(window, qtbot, "# 示例\n\n```python\nabc\ndef\n```\n")
    line = ".cm-content .cm-line:first-child"
    qtbot.waitUntil(lambda: script(qtbot, page, f"!!document.querySelector('{line}')"))
    click_web_control(qtbot, page, line)
    qtbot.waitUntil(lambda: script(qtbot, page, "document.activeElement.matches('.cm-content')"))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_End)
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_X)
    qtbot.waitUntil(lambda: script(qtbot, page, f"document.querySelector('{line}').textContent === 'abcx'"))
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, "document.activeElement.matches('.cm-content')"))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: page.pending or page.sequence > 0)
    assert "abcxy\ndef" in saved_source(view)
