"""从正文转成代码块时，编辑、撤销、保存和重开应保持选区的行结构。"""

import json

import pytest
from mindmap_core.formats import load_directory
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

from .markdown_helpers import click_web_control, insert, opened, script
from .markdown_helpers import window as window

_CTRL = Qt.KeyboardModifier.ControlModifier
_CODE = '[data-top-bar-item="code-block"]'
_SOURCE = 'JSON.parse(window.mindmap.snapshot()).source'
_LINES = """Array.from(document.querySelectorAll('.cm-content .cm-line'),
                      line => line.textContent).join('\\n')"""


def _paste(qtbot, page, text):
    if QApplication.platformName() != "offscreen":
        pytest.skip("仅使用离屏平台私有剪贴板")
    script(qtbot, page, "document.querySelector('.ProseMirror').focus()")
    QApplication.clipboard().setText(text)
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_V, _CTRL)
    qtbot.waitUntil(lambda: bool(script(qtbot, page, _SOURCE)))


@pytest.mark.parametrize(("method", "expected"), [
    ("paste", 'def run():\n    print("你好")\n\nrun()'),
    ("paste", "def run():\n    a = 1\n\n    return a\n\nrun()"),
    ("paste", "def run():\n    a = 1\n\n    return a"),
    ("paste", "# 说明\ndef run():\n    a = 1\n\n    return a"),
    ("paragraph", 'def run():\n    print("你好")\n\nrun()'),
    ("shift", "import math\nprint(10 * 2)\nprint(math.pi)"),
    ("more", "import math\nprint(10 * 2)\nprint(math.pi)"),
], ids=["paste", "indent", "last-indent", "comment", "paragraph", "shift", "more"])
def test_code_block_roundtrip(window, qtbot, method, expected):
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    proxy = page.web.focusProxy()
    if method in ("paste", "more"):
        if method == "more":
            page.web.setFixedWidth(410)
        _paste(qtbot, page, expected)
    else:
        modifier = Qt.KeyboardModifier.NoModifier
        if method == "shift":
            modifier = Qt.KeyboardModifier.ShiftModifier
        for index, line in enumerate(expected.split("\n")):
            if index:
                qtbot.keyClick(proxy, Qt.Key.Key_Return, modifier)
                selector, count = ".ProseMirror p", index + 1
                if method == "shift":
                    selector, count = ".ProseMirror p br:not(.ProseMirror-trailingBreak)", index
                query = f"document.querySelectorAll('{selector}').length"
                qtbot.waitUntil(lambda: script(qtbot, page, query) == count)
            if line:
                insert(qtbot, page, line)

    before = script(qtbot, page, _SOURCE)
    qtbot.keyClick(proxy, Qt.Key.Key_A, _CTRL)
    qtbot.waitUntil(lambda: script(qtbot, page, "!!getSelection().toString()"))
    if method == "more":
        click_web_control(qtbot, page, ".top-bar-more")
        # 由顶栏实际隐藏的命令确定顺序，避免把测试绑到菜单中的固定序号。
        index = script(qtbot, page, """Array.from(document.querySelectorAll(
            '[data-top-bar-item][hidden]')).indexOf(document.querySelector('%s'))""" % _CODE)
        assert index >= 0
        click_web_control(qtbot, page, f"#top-bar-menu button:nth-of-type({int(index) + 1})")
    else:
        click_web_control(qtbot, page, _CODE)
    qtbot.waitUntil(lambda: script(qtbot, page, _SOURCE) != before)
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('.cm-content')"))
    assert script(qtbot, page, "document.querySelectorAll('.cm-content').length") == 1
    assert script(qtbot, page, _LINES) == expected
    converted = script(qtbot, page, _SOURCE)
    assert converted.strip() == f"```\n{expected}\n```"
    qtbot.keyClick(proxy, Qt.Key.Key_Z, _CTRL)
    qtbot.waitUntil(lambda: script(qtbot, page, _SOURCE) == before)
    qtbot.keyClick(proxy, Qt.Key.Key_Y, _CTRL)
    qtbot.waitUntil(lambda: script(qtbot, page, _SOURCE) == converted)
    assert view.document.save()
    saved = load_directory(view.document.path)
    assert saved.root.extension_pages["markdown"]["data"]["source"] == converted
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: script(qtbot, page, _LINES) == expected)


def test_code_block_drag_selection(window, qtbot):
    """只拖选中间两行，前后段落与原有 Markdown 粘贴格式均保留。"""
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    _paste(qtbot, page, "# 示例\n\nfirst()\n\nsecond()\n\n**结尾**")
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('p strong')"))
    points = script(qtbot, page, """
        JSON.stringify(Array.from(document.querySelectorAll('.ProseMirror > p')).slice(0, 2)
            .map((p, i) => {
                const r = p.getBoundingClientRect()
                return [i ? r.right - 2 : r.left + 1, r.y + r.height / 2]
            }))
    """)
    start, end = (QPoint(round(x), round(y)) for x, y in json.loads(points))
    proxy = page.web.focusProxy()
    qtbot.mousePress(proxy, Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(proxy, end)
    qtbot.mouseRelease(proxy, Qt.MouseButton.LeftButton, pos=end)
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().toString().includes('second()')"))
    click_web_control(qtbot, page, _CODE)
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('.cm-content')"))
    assert script(qtbot, page, _SOURCE).strip() == "# 示例\n\n```\nfirst()\nsecond()\n```\n\n**结尾**"


def test_code_block_partial_selection(window, qtbot):
    """选区落在两段中间时，快捷键只转换选区中的文字。"""
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    _paste(qtbot, page, "开头first()\n\nsecond()结尾")
    script(qtbot, page, """
        const [first, second] = document.querySelectorAll('.ProseMirror > p')
        getSelection().setBaseAndExtent(first.firstChild, 2, second.firstChild, 8)
    """)
    qtbot.waitUntil(lambda: script(qtbot, page, "getSelection().toString().endsWith('second()')"))
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_C, _CTRL | Qt.KeyboardModifier.AltModifier)
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('.cm-content')"))
    assert script(qtbot, page, _SOURCE).strip() == "开头\n\n```\nfirst()\nsecond()\n```\n\n结尾"
