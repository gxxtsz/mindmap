"""用真实 Qt WebEngine 和本地 Crepe 验证节点文档端到端行为。"""

import json

import pytest
from mindmap_app.app import build_window
from mindmap_core import MindMapError
from mindmap_core.formats import load_directory
from mindmap_qt_editor.markdown.editor import MarkdownPage
from PySide6.QtCore import QBuffer, QEvent, QIODevice, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QHoverEvent, QImage
from PySide6.QtWidgets import QApplication, QMessageBox, QToolButton


@pytest.fixture
def window(qtbot, tmp_path):
    result = build_window(storage_dir=tmp_path / "配置", restore=False)
    qtbot.addWidget(result, before_close_func=lambda item: item.dispose())
    result.resize(1240, 840)
    result.show()
    assert result.new_document(tmp_path / "主体")
    yield result
    # pytest-qt 关闭窗口后用 deleteLater 释放控件。离屏测试没有持续运行的
    # 主事件循环，需在 QApplication 销毁前处理最后一批 WebEngine 页面。
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def script(qtbot, page, code):
    results = []
    page.web.page().runJavaScript(code, results.append)
    qtbot.waitUntil(lambda: bool(results), timeout=5000)
    return results[0]


def opened(qtbot, window, view):
    page = view.pages.page
    assert isinstance(page, MarkdownPage), window.operation_log.plain_text()
    qtbot.waitUntil(lambda: page.ready or "失败" in page.message.text(), timeout=10000)
    assert page.ready, window.operation_log.plain_text()
    return page


def insert(qtbot, page, text):
    assert script(qtbot, page, """
        document.querySelector('.ProseMirror').focus();
        document.execCommand('insertText', false, %s)
    """ % json.dumps(text))


def click_web_control(qtbot, page, selector):
    """让 WebEngine 接收实际按下和抬起事件，验证鼠标操作时选区不会被按钮抢走。"""
    point = script(qtbot, page, """
        (() => {
            const box = document.querySelector(%s)?.getBoundingClientRect()
            return box?.width && JSON.stringify([box.x + box.width / 2, box.y + box.height / 2])
        })()
    """ % json.dumps(selector))
    assert point, selector
    x, y = json.loads(point)
    qtbot.mouseClick(page.web.focusProxy(), Qt.MouseButton.LeftButton, pos=QPoint(round(x), round(y)))


def test_markdown_toolbar_resize_and_readonly(window, qtbot):
    """分屏宽度往返变化时，命令只能出现在顶栏或菜单之一，切换编辑权限也能重新布局。"""
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    layout = """
        (() => {
            const bar = document.querySelector('.milkdown-top-bar')
            const row = bar.querySelector('.top-bar-inner')
            const more = bar.querySelector('.top-bar-more')
            const controls = [...bar.querySelectorAll('[data-top-bar-item]')]
            const visible = controls.filter(item => item.offsetWidth)
            return bar.offsetHeight === 40 && row.scrollWidth <= row.clientWidth &&
                controls.length === 14 && controls.every(item => item.hidden === !item.offsetWidth) &&
                visible.every(item => item.offsetWidth === 32 && item.offsetHeight === 32) &&
                (more.offsetWidth > 0) === (visible.length < controls.length) &&
                document.documentElement.scrollWidth === document.documentElement.clientWidth &&
                innerWidth === %d && %s
        })()
    """
    wide = layout % (840, "visible.length === 14")
    narrow = layout % (400, "visible.length > 2 && visible.length < 14")
    page.web.setFixedWidth(840)
    qtbot.waitUntil(lambda: script(qtbot, page, wide))
    for _ in range(2):
        page.web.setFixedWidth(400)
        qtbot.waitUntil(lambda: script(qtbot, page, narrow))
        click_web_control(qtbot, page, ".top-bar-more")
        qtbot.waitUntil(lambda: script(qtbot, page, """
            (() => {
                const hidden = [...document.querySelectorAll('[data-top-bar-item][hidden]')]
                const items = [...document.querySelectorAll('#top-bar-menu button')]
                return items.length === hidden.length && items.length > 0 &&
                    items.every((item, i) => item.textContent.trim() === hidden[i].title)
            })()
        """))
        page.web.setFixedWidth(840)
        qtbot.waitUntil(lambda: script(qtbot, page, wide))
        assert script(qtbot, page, "document.querySelector('#top-bar-menu').hidden")
    page.web.setFixedWidth(400)
    qtbot.waitUntil(lambda: script(qtbot, page, narrow))
    click_web_control(qtbot, page, ".top-bar-more")
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('#top-bar-menu button')"))
    window.application._set_read_only(True)
    qtbot.waitUntil(lambda: script(qtbot, page, """
        !document.querySelector('.milkdown-top-bar').offsetHeight &&
        document.querySelector('#top-bar-menu').hidden
    """))
    window.application._set_read_only(False)
    qtbot.waitUntil(lambda: script(qtbot, page, narrow))


def test_markdown_more_preserves_selection(window, qtbot):
    """鼠标和键盘从「更多」执行同一命令，操作原选区且每次只切换一次格式。"""
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    page.web.setFixedWidth(218)
    insert(qtbot, page, "选中这段文字")
    script(qtbot, page, """
        const textNode = document.querySelector('.ProseMirror p').firstChild
        getSelection().setBaseAndExtent(textNode, 0, textNode, 4)
    """)
    qtbot.waitUntil(lambda: script(qtbot, page, """
        getSelection().toString() === '选中这段' &&
        document.querySelector('[data-top-bar-item="strikethrough"]').hidden
    """))
    click_web_control(qtbot, page, ".top-bar-more")
    qtbot.waitUntil(lambda: script(qtbot, page, """
        document.querySelector('#top-bar-menu button')?.textContent.trim() === '删除线'
    """))
    click_web_control(qtbot, page, "#top-bar-menu button")
    qtbot.waitUntil(lambda: script(qtbot, page, """
        document.querySelector('.ProseMirror del')?.textContent === '选中这段' &&
        getSelection().toString() === '选中这段' && document.querySelector('#top-bar-menu').hidden
    """))
    script(qtbot, page, "document.querySelector('.top-bar-more').focus()")
    proxy = page.web.focusProxy()
    qtbot.keyClick(proxy, Qt.Key.Key_Down)
    focused = "document.activeElement.matches('#top-bar-menu button.active')"
    qtbot.waitUntil(lambda: script(qtbot, page, focused))
    qtbot.keyClick(proxy, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: script(qtbot, page, "document.activeElement.matches('.top-bar-more')"))
    qtbot.keyClick(proxy, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: script(qtbot, page, focused))
    qtbot.keyClick(proxy, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: script(qtbot, page, """
        !document.querySelector('.ProseMirror del') && getSelection().toString() === '选中这段' &&
        document.activeElement.matches('.ProseMirror')
    """))
    assert view.document.save()
    saved = view.engine.extension_page(view.engine.root_id, "markdown")["data"]
    assert saved["source"].rstrip("\n") == "选中这段文字"


def test_markdown_layout_theme_and_wide_blocks(window, qtbot):
    """正文、代码和表格对齐，主题切换保留正文，分屏内溢出的内容只能在块内横向滚动。"""
    view = window.documents.active
    columns = "|".join(f"参数{i}" for i in range(14))
    source = "# CMake\n\n配置项目\n\n~~~cpp\nint main() { " + "long value; " * 20 + "}\n~~~\n\n"
    source += f"|{columns}|\n" + "|---" * 14 + f"|\n|{columns}|\n\n## 运行测试\n\n" + "测试\n\n" * 30
    view.engine.set_markdown_document(view.engine.root_id, {"source": source, "images": []})
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    page.web.setFixedWidth(1120)
    qtbot.waitUntil(lambda: script(qtbot, page, """
        (() => {
            const elements = document.querySelectorAll('.ProseMirror > :is(p,h1,.milkdown-code-block), ' +
                '.table-wrapper')
            const width = document.documentElement.clientWidth
            return width >= 1000 && elements.length > 3 && [...elements].every(e => {
                const r = e.getBoundingClientRect()
                return r.width === 840 && Math.abs(r.x * 2 + r.width - width) < 2
            })
        })()
    """))
    assert script(qtbot, page, """
        document.querySelector('h1').offsetTop <= 24 &&
        getComputedStyle(document.querySelector('h1')).fontSize === '28px' &&
        getComputedStyle(document.querySelector('.ProseMirror > p')).lineHeight === '28px'
    """)
    for theme in ("dark", "light"):
        window.manager.set_theme(theme)
        qtbot.waitUntil(lambda: script(qtbot, page, "document.body.classList.contains('dark')") ==
                        (theme == "dark"))
        color = script(qtbot, page, """
            getComputedStyle(document.querySelector('.milkdown-code-block')).backgroundColor
        """)
        assert color == ("rgb(37, 40, 46)" if theme == "dark" else "rgb(243, 246, 250)")
        assert page.sequence == 0 and not page.pending
    page.web.setFixedWidth(400)
    qtbot.waitUntil(lambda: script(qtbot, page, """
        innerWidth === 400 && ['.cm-scroller','.table-wrapper'].every(selector => {
            const element = document.querySelector(selector)
            return element && element.scrollWidth > element.clientWidth &&
                   getComputedStyle(element).overflowX === 'auto'
        })
    """))
    page.bridge.jump.emit(1)
    qtbot.waitUntil(lambda: script(qtbot, page, """
        Math.abs(document.querySelector('h2').getBoundingClientRect().top - 52) <= 1 &&
        document.documentElement.scrollWidth === document.documentElement.clientWidth
    """))


def test_markdown_table_tools_after_scrolling(window, qtbot):
    """宽表格滚动后仍能增删行列，菜单避开顶栏和右侧边界，删除操作命中新建的空行列。"""
    view = window.documents.active
    columns = "|".join(f"参数{i}" for i in range(12))
    source = f"|{columns}|\n" + "|---" * 12 + f"|\n|{columns}|\n|{columns}|"
    view.engine.set_markdown_document(view.engine.root_id, {"source": source, "images": []})
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    page.web.setFixedWidth(400)
    qtbot.waitUntil(lambda: script(qtbot, page, "innerWidth === 400"))
    script(qtbot, page, "document.querySelector('.table-wrapper').scrollLeft = 360")
    position = """
        document.querySelector('.table-wrapper').scrollLeft === 360 &&
        document.documentElement.scrollWidth === document.documentElement.clientWidth
    """
    qtbot.waitUntil(lambda: script(qtbot, page, position))
    # 在可见列内移动到单元格中部、下边界及右边界，分别触发选列、加行和加列。
    hover = """
        (() => {
            const cell = document.querySelectorAll('table.children td')[%d]
            const rect = cell.getBoundingClientRect()
            cell.dispatchEvent(new PointerEvent('pointermove', {
                bubbles: true, clientX: rect.right - %d, clientY: rect.bottom - %d
            }))
        })()
    """
    content = "JSON.stringify([...document.querySelectorAll('table.children tr')].map(r => r.textContent))"
    original = script(qtbot, page, content)
    script(qtbot, page, hover % (6, 40, 18))
    qtbot.waitUntil(lambda: script(qtbot, page, """
        !!document.querySelector('[data-role="col-drag-handle"][data-show="true"]')
    """))
    click_web_control(qtbot, page, '[data-role="col-drag-handle"]')
    qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('.selectedCell')"))
    assert script(qtbot, page, position)
    script(qtbot, page, hover % (6, 40, 2))
    qtbot.waitUntil(lambda: script(qtbot, page, """
        !!document.querySelector('[data-role="x-line-drag-handle"][data-show="true"]')
    """))
    assert script(qtbot, page, position)
    click_web_control(qtbot, page, '[data-role="x-line-drag-handle"] .add-button')
    rows = "document.querySelectorAll('table.children tr').length"
    qtbot.waitUntil(lambda: script(qtbot, page, rows) == 4)
    assert script(qtbot, page, position)
    assert script(qtbot, page, "document.querySelector('td.selectedCell')?.textContent === ''")
    qtbot.waitUntil(lambda: script(qtbot, page, """
        !!document.querySelector('[data-role="row-drag-handle"] button')?.offsetWidth
    """))
    click_web_control(qtbot, page, '[data-role="row-drag-handle"] button')
    qtbot.waitUntil(lambda: script(qtbot, page, rows) == 3)
    assert script(qtbot, page, position)
    assert script(qtbot, page, content) == original

    script(qtbot, page, hover % (8, 2, 18))
    qtbot.waitUntil(lambda: script(qtbot, page, """
        !!document.querySelector('[data-role="y-line-drag-handle"][data-show="true"]')
    """))
    click_web_control(qtbot, page, '[data-role="y-line-drag-handle"] .add-button')
    qtbot.waitUntil(lambda: script(qtbot, page, """
        (() => {
            const group = document.querySelector('[data-role="col-drag-handle"] .button-group')
            const box = group.getBoundingClientRect()
            return document.querySelectorAll('table.children th').length === 13 &&
                document.querySelector('th.selectedCell')?.textContent === '' &&
                box.width && box.left >= 0 && box.right <= document.documentElement.clientWidth &&
                box.top >= document.querySelector('.milkdown-top-bar').getBoundingClientRect().bottom
        })()
    """))
    assert script(qtbot, page, position)
    click_web_control(qtbot, page, '[data-role="col-drag-handle"] button[aria-label="删除列"]')
    qtbot.waitUntil(lambda: script(qtbot, page, "document.querySelectorAll('table.children th').length === 12"))
    assert script(qtbot, page, position)
    assert script(qtbot, page, content) == original


def test_create_edit_save_and_return(window, qtbot):
    view = window.documents.active
    view.canvas.select_nodes([view.engine.root_id])
    action = view.canvas.action("markdown_document")
    assert action.isVisible() and action.text() == "新建 Markdown 文档"
    action.trigger()
    page = opened(qtbot, window, view)
    assert page.editable
    assert view.pages.currentWidget() is view.pages.detail, window.operation_log.plain_text()
    assert page.outline.isVisible()
    assert page.outline.empty_label.isVisible() and page.outline.topLevelItemCount() == 0
    assert window.application._outline_stack.currentWidget() is page.outline, window.operation_log.plain_text()
    assert action.text() == "打开 Markdown 文档"
    insert(qtbot, page, "这是正文")
    assert view.document.save()
    saved = load_directory(view.document.path)
    assert "这是正文" in saved.root.extension_pages["markdown"]["data"]["source"]
    bar = view.pages.navigation
    assert len(bar.entries) == 1 and bar.entries[0].node_id == view.engine.root_id
    assert bar.entries[0].page_id == view.pages.current_page_id
    assert bar.back_button.isEnabled()
    insert(qtbot, page, "返回前的输入")
    qtbot.mouseClick(bar.back_button, Qt.MouseButton.LeftButton)
    assert not view.pages.active
    assert window.application._outline_stack.currentWidget() is view.panels.outline
    assert window.manager.states["recent_pages"].visible
    assert "返回前的输入" in view.engine.extension_page(view.engine.root_id, "markdown")["data"]["source"]
    assert view.canvas.node_items[view.engine.root_id].markdown_control.can_activate()


def test_document_remove_button_follows_page_and_confirms_deletion(window, qtbot, monkeypatch):
    """共用的图标按钮随页面切换提示，取消不离开，确认只删除当前文档且可以撤销。"""
    view = window.documents.active
    pages, engine = view.pages, view.engine
    node = engine.root_id
    engine.set_extension_page(node, "future", {"内容": "保留"})
    assert pages.open_page(node, "markdown", create=True)
    page = opened(qtbot, window, view)
    button = pages.remove_button
    assert button.isVisible() and not button.text() and not button.icon().isNull()
    assert button.toolTip() == button.accessibleName() == "删除文档…"
    assert button.size() == QSize(28, 28) and button.iconSize() == QSize(16, 16)
    assert button.focusPolicy() == Qt.FocusPolicy.TabFocus
    icon_key = button.icon().cacheKey()
    window.manager.set_theme("dark")
    assert button.icon().cacheKey() != icon_key

    prompts = []
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No])

    def confirm(parent, title, message):
        prompts.append(message)
        return next(answers)

    monkeypatch.setattr(QMessageBox, "question", confirm)
    insert(qtbot, page, "需要保留的正文")
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    assert pages.page is page and len(prompts) == 1 and "Markdown 文档" in prompts[0]
    assert "需要保留的正文" in engine.extension_page(node, "markdown")["data"]["source"]
    button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.keyClick(button, Qt.Key.Key_Space)
    assert not pages.active and engine.extension_page(node, "markdown") is None
    assert engine.extension_page(node, "future")["data"] == {"内容": "保留"}
    engine.undo()
    assert "需要保留的正文" in engine.extension_page(node, "markdown")["data"]["source"]

    assert pages.open_page(node, "future")
    assert button.toolTip() == button.accessibleName() == "删除此详情页…"
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    assert pages.active and "扩展详情页" in prompts[-1]


def test_document_path_keeps_canvas_pages_and_owner(window, qtbot, monkeypatch):
    """三级子导图仍能逐级跳转，最后一项仅用文档图标和节点名标记当前页。"""
    view = window.documents.active
    canvas, engine = view.canvas, view.engine
    engine.update_node(engine.root_id, text="第二大脑")
    root = engine.root_id
    for branch, title in (("07. 工程与技术科学", "计算机"), ("软件", "软件开发"), ("编程语言", "C 和 C++")):
        parent = engine.add_child(root, branch)
        page_id = engine.create_submap(engine.add_child(parent, title))
        root = engine.page_document(page_id).root_id
    owner = engine.add_child(engine.add_child(root, "工具链"), "CMake")
    assert view.pages.open_page(owner, "markdown", create=True)
    opened(qtbot, window, view)
    # 保存也会递增修订号，先写入示例，避免计入随后的纯导航断言。
    assert view.document.save()
    bar = view.pages.navigation
    pages = ["第二大脑", "计算机", "软件开发", "C 和 C++"]
    full = "第二大脑 › 07. 工程与技术科学 › 计算机 › 软件 › 软件开发 › 编程语言 › C 和 C++ › 工具链 › CMake › Markdown 文档"
    assert bar.full_path == bar.accessibleDescription() == full
    assert bar.entries[:-1] == canvas.path_navigation.entries
    assert bar.entries[-1].page_id == view.pages.current_page_id and bar.entries[-1].node_id == owner
    requests = []
    bar.navigate_requested.connect(lambda page, node: requests.append((page, node)))
    revision = engine.revision
    for theme in ("dark", "light"):
        window.manager.set_theme(theme)
        QApplication.processEvents()
        buttons = [button for button in bar.findChildren(QToolButton)
                   if button.isVisible() and button is not bar.back_button]
        assert [button.text() for button in buttons] == [*pages, "CMake"]
        assert [button.property("page_kind") for button in buttons] == ["main", "submap", "submap", "submap", "markdown"]
        last = buttons[-1]
        assert last.property("last") and not last.icon().isNull()
        assert last.toolTip() == last.accessibleDescription() == full
        assert last.focusPolicy() == Qt.FocusPolicy.NoFocus
        qtbot.mouseClick(last, Qt.MouseButton.LeftButton)
        assert view.pages.active and not requests
    qtbot.mouseClick(bar.back_button, Qt.MouseButton.LeftButton)
    assert not view.pages.active and canvas.current_page_id == page_id and canvas.selected_node_ids() == [owner]
    assert canvas.path_navigation.full_path == " › ".join(pages)
    view.pages.open_markdown(owner)
    opened(qtbot, window, view)
    target = bar.entries[2]
    parent_button = next(button for button in bar.findChildren(QToolButton)
                         if button.isVisible() and button.text() == "软件开发")
    qtbot.mouseClick(parent_button, Qt.MouseButton.LeftButton)
    assert requests == [(target.page_id, target.node_id)]
    assert not view.pages.active and canvas.current_page_id == target.page_id
    assert canvas.selected_node_ids() == [target.node_id]
    view.pages.open_markdown(owner)
    opened(qtbot, window, view)
    menu = bar._menu()
    monkeypatch.setattr(bar, "_menu", lambda: menu)
    ancestors = []

    def navigate_to_root():
        copy, navigate = menu.actions()
        copy.trigger()
        actions = navigate.menu().actions()
        ancestors.extend(action.text() for action in actions)
        menu.close()
        actions[0].trigger()

    QTimer.singleShot(0, navigate_to_root)
    bar.customContextMenuRequested.emit(QPoint())
    assert QApplication.clipboard().text() == full
    assert ancestors == full.split(" › ")[:-2]
    assert not view.pages.active and canvas.current_page_id is None and canvas.selected_node_ids() == [engine.root_id]
    assert engine.revision == revision


def test_document_on_page_root_keeps_same_named_pages_without_repeating_owner(window, qtbot):
    """页面根同时拥有文档时只出现一次，同名但不同标识的页面都应保留。"""
    view = window.documents.active
    engine = view.engine
    engine.update_node(engine.root_id, text="同名")
    page_id = engine.create_submap(engine.add_child(engine.root_id, "同名"))
    owner = engine.page_document(page_id).root_id
    assert view.pages.open_page(owner, "markdown", create=True)
    opened(qtbot, window, view)
    bar = view.pages.navigation
    assert [entry.text for entry in bar.entries] == ["同名", "同名"]
    assert [entry.node_id for entry in bar.entries] == [engine.root_id, owner]
    assert [bar.page_kinds[entry.page_id] for entry in bar.entries] == ["main", "markdown"]
    assert bar.full_path == "同名 › 同名 › Markdown 文档"
    qtbot.mouseClick(bar.back_button, Qt.MouseButton.LeftButton)
    assert view.current_page_key() == (page_id, None)
    assert view.canvas.selected_node_ids() == [owner]


def test_document_breadcrumb_preserves_cursor_draft_and_history(window, qtbot):
    """点击路径栏中的文档名不离开正文，返回与前进后退仍使用文档标识。"""
    view = window.documents.active
    engine = view.engine
    owner = engine.add_child(engine.root_id, "CMake")
    assert view.pages.open_page(owner, "markdown", create=True)
    page = opened(qtbot, window, view)
    bar = view.pages.navigation
    document_key = view.current_page_key()
    insert(qtbot, page, "保留光标")
    last = next(button for button in bar.findChildren(QToolButton)
                if button.isVisible() and button.property("last"))
    position = last.mapTo(window, last.rect().center())
    state = """JSON.stringify([document.activeElement.className, getSelection().anchorOffset,
                               scrollY, document.querySelector('.ProseMirror').innerText])"""
    before = json.loads(script(qtbot, page, state))
    assert "ProseMirror" in before[0] and before[1] == 4
    # 通过实际窗口分发点击，确保静态末项不会使编辑器失去焦点。
    qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=position)
    assert view.pages.page is page and view.current_page_key() == document_key
    assert json.loads(script(qtbot, page, state)) == before
    qtbot.mouseClick(bar.back_button, Qt.MouseButton.LeftButton)
    assert view.current_page_key() == (None, None)
    assert "保留光标" in engine.extension_page(owner, "markdown")["data"]["source"]
    view.navigate_page_history(forward=False)
    restored = opened(qtbot, window, view)
    assert view.current_page_key() == document_key and bar.entries[-1].text == "CMake"
    assert "保留光标" in script(qtbot, restored, "document.querySelector('.ProseMirror').innerText")
    view.navigate_page_history(forward=True)
    assert view.current_page_key() == (None, None)


def test_narrow_document_path_keeps_parent_actions_and_disables_current(window, qtbot):
    """最窄路径栏的菜单保留上级跳转，当前文档跟随节点改名并保持不可点击。"""
    view = window.documents.active
    engine = view.engine
    owner = engine.add_child(engine.root_id, "原名")
    assert view.pages.open_page(owner, "markdown", create=True)
    opened(qtbot, window, view)
    bar = view.pages.navigation
    bar.setFixedWidth(105)
    engine.update_node(owner, text="新的文档名")
    qtbot.waitUntil(lambda: bar.entries[-1].text == "新的文档名")
    QApplication.processEvents()
    overflow = next(button for button in bar.findChildren(QToolButton)
                    if button.isVisible() and button.text() == "…")
    parent, current = overflow.menu().actions()
    assert parent.isEnabled() and not current.isEnabled()
    assert current.text() == "新的文档名" and not current.icon().isNull()
    assert overflow.toolTip() == bar.full_path and bar.full_path.endswith(" › 新的文档名 › Markdown 文档")
    current.trigger()
    assert view.pages.active
    parent.trigger()
    assert not view.pages.active and view.canvas.selected_node_ids() == [engine.root_id]


def test_menu_scope_and_readonly(window):
    view = window.documents.active
    action = view.pages.markdown_action
    image = QImage(5, 5, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.blue)
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    node = view.engine.add_image_child(view.engine.root_id, bytes(buffer.data()), width=42)
    view.canvas.select_nodes([node])
    assert not action.isVisible()
    view.canvas.select_nodes([view.engine.root_id, node])
    assert not action.isVisible()
    view.canvas.select_nodes([view.engine.root_id])
    view.canvas.set_editable(False)
    assert action.isVisible() and not action.isEnabled()
    view.canvas.set_editable(True)
    view.canvas.open_node_graph(create=True)
    assert not action.isVisible()


def test_toolbar_history_commits_first_and_failed_flush_keeps_draft(window, qtbot, monkeypatch):
    view = window.documents.active
    key = view.engine.root_id
    view.pages.open_page(key, "markdown", create=True)
    page = opened(qtbot, window, view)
    insert(qtbot, page, "立即撤销")
    view.canvas.action("undo").trigger()
    assert view.pages.page is page
    assert view.engine.extension_page(key, "markdown")["data"]["source"] == ""
    view.canvas.action("redo").trigger()
    assert "立即撤销" in view.engine.extension_page(key, "markdown")["data"]["source"]

    def fail(*_):
        raise MindMapError("模拟写入失败")

    with monkeypatch.context() as patch:
        patch.setattr(view.engine, "set_markdown_document", fail)
        patch.setattr(QMessageBox, "question", lambda *_: pytest.fail("草稿提交失败时不应询问删除"))
        insert(qtbot, page, "保留草稿")
        qtbot.mouseClick(view.pages.remove_button, Qt.MouseButton.LeftButton)
        assert view.pages.page is page and page.pending
        qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
        assert view.pages.page is page and page.pending
        assert not view.document.save()
    assert view.document.save()
    assert "保留草稿" in load_directory(view.document.path).root.extension_pages["markdown"]["data"]["source"]


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_document_outline_matches_map_rows(window, qtbot, theme):
    """将相同标题树放进同一个大纲侧栏，逐像素比较分支、叶节点、选中行和行距。"""
    view = window.documents.active
    engine = view.engine
    engine.update_node(engine.root_id, text="项目规划")
    group = engine.add_child(engine.root_id, "传感器")
    engine.add_child(group, "里程计")
    engine.add_child(group, "激光雷达")
    engine.add_child(engine.root_id, "路径规划")
    source = "# 项目规划\n\n## 传感器\n\n### 里程计\n\n### 激光雷达\n\n## 路径规划"
    engine.set_markdown_document(engine.root_id, {"source": source, "images": []})
    view.canvas.select_nodes([engine.root_id])
    window.manager.activate("outline", focus=False)
    window.manager.set_theme(theme)
    original = view.panels.outline
    original.expandAll()
    qtbot.waitUntil(original.isVisible)

    def viewport_images(outline):
        # 离屏窗口的初始鼠标位置可能落在首行，清除两边的悬停底色后再比较选中圆角。
        viewport = outline.viewport()
        QApplication.sendEvent(viewport, QEvent(QEvent.Type.Leave))
        selected = viewport.grab().toImage()
        root = outline.model().index(0, 0)
        child = outline.model().index(0, 0, root)
        # Windows 隔离桌面无法控制系统指针，直接向视口发送从根行移动到子行的悬停事件。
        start = outline.visualRect(root).center()
        end = outline.visualRect(child).center()
        QApplication.sendEvent(viewport, QHoverEvent(QEvent.Type.HoverMove, end, viewport.mapToGlobal(end), start))
        hovered = viewport.grab().toImage()
        assert selected != hovered
        return selected, hovered

    expected = viewport_images(original)

    view.pages.open_markdown(engine.root_id)
    page = opened(qtbot, window, view)
    tree = page.outline
    qtbot.waitUntil(lambda: tree.currentItem() is not None)
    assert not tree.empty_label.isVisible()
    assert tree.font().pixelSize() == original.font().pixelSize()
    assert tree.indentation() == original.indentation()
    assert viewport_images(tree) == expected

    root = tree.topLevelItem(0)
    root.setExpanded(False)
    window.manager.set_theme("dark" if theme == "light" else "light")
    assert not root.isExpanded() and tree.currentItem() is root
    assert tree.styleSheet() == original.styleSheet()


def test_document_outline_header_uses_current_page_depth(window, qtbot):
    """从真实标题栏切换层级，确认只读文档和导图收藏模式各自保留状态。"""
    view = window.documents.active
    original = view.panels.outline
    original.set_display_depth(4)
    original.set_favorites_only(True)
    engine = view.engine
    engine.set_markdown_document(engine.root_id, {"source": "# 主题\n\n## 章节\n\n### 说明", "images": []})
    assert view.document.save()
    view.pages.open_markdown(engine.root_id)
    page = opened(qtbot, window, view)
    tree = page.outline
    qtbot.waitUntil(lambda: tree.topLevelItemCount() == 1)
    window.application._set_read_only(True)
    window.manager.activate("outline", focus=False)
    QApplication.processEvents()
    button, favorite = window.manager.panel("outline").action_buttons
    assert button.defaultAction() is window.application._depth_action
    assert button.isVisible() and button.isEnabled() and not favorite.isVisible()
    assert button.defaultAction().menu() is tree.depth_menu
    assert not button.icon().isNull() and button.text() == "所有层"
    revision = engine.revision
    popped = []

    def choose_depth():
        menu = tree.depth_menu
        popped.append(menu.isVisible())
        action = menu.actions()[2]
        qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
        menu.close()

    QTimer.singleShot(0, choose_depth)
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert popped == [True] and button.text() == "2层" and button.toolTip() == "显示层级数：2层"
    assert tree.topLevelItem(0).isExpanded() and not tree.topLevelItem(0).child(0).isExpanded()
    assert engine.revision == revision and not page.editable
    window.manager.set_theme("dark")
    assert button.defaultAction().menu() is tree.depth_menu and button.text() == "2层"
    view.pages.close_page()
    assert button.defaultAction().menu() is original.depth_menu
    assert original.favorites_only and not button.isEnabled() and original.display_depth == 4
    view.pages.open_markdown(engine.root_id)
    restored = opened(qtbot, window, view).outline
    qtbot.waitUntil(lambda: restored.topLevelItemCount() == 1)
    assert restored.display_depth == 2 and not restored.topLevelItem(0).child(0).isExpanded()
    assert button.defaultAction().menu() is restored.depth_menu and button.isEnabled()


def test_document_outline_depth_follows_active_tab(window, qtbot):
    """两个标签打开同一文档时，切换标签只切换标题栏绑定，不改另一棵树。"""
    first = window.documents.active
    first.pages.open_page(first.engine.root_id, "markdown", create=True)
    left = opened(qtbot, window, first).outline
    left.set_display_depth(3)
    assert first.duplicate()
    second = window.documents.active
    right = opened(qtbot, window, second).outline
    right.set_display_depth(1)
    action = window.application._depth_action
    assert action.menu() is right.depth_menu and action.text() == "1层"
    window.documents.activate_view(first.id)
    assert action.menu() is left.depth_menu and action.text() == "3层"
    right.set_display_depth(2)
    assert action.menu() is left.depth_menu and action.text() == "3层"
    window.documents.activate_view(second.id)
    assert action.menu() is right.depth_menu and action.text() == "2层"


def test_heading_outline_scroll_and_edit(window, qtbot):
    view = window.documents.active
    long_text = "这是段落。\n\n" * 26
    source = "# 项目规划\n\n## 重名\n\n### 三级\n\n#### 四级\n\n##### 五级\n\n###### 六级\n\n"
    source += "~~~python\n# 这是注释\n~~~\n\n" + long_text + "## 重名\n\n" + long_text
    view.engine.set_markdown_document(view.engine.root_id, {"source": source, "images": []})
    view.pages.open_markdown(view.engine.root_id)
    page = opened(qtbot, window, view)
    tree = page.outline
    qtbot.waitUntil(lambda: tree.topLevelItemCount() > 0 and tree.topLevelItem(0).text(0) == "项目规划")
    root = tree.topLevelItem(0)
    assert tree.topLevelItemCount() == 1 and root.childCount() == 2
    assert root.child(0).child(0).child(0).child(0).child(0).text(0) == "六级"
    tree.itemClicked.emit(root.child(1), 0)
    qtbot.waitUntil(lambda: page.scroll > 500 and tree.currentItem() is root.child(1))
    root.setExpanded(False)
    assert tree.currentItem() is root
    root.setExpanded(True)
    assert tree.currentItem() is root.child(1)
    script(qtbot, page, "window.scrollTo(0, 0)")
    qtbot.waitUntil(lambda: tree.currentItem() is root)
    script(qtbot, page, """
        const title = document.querySelector('.ProseMirror h1')
        window.getSelection().selectAllChildren(title)
        document.execCommand('insertText', false, '新标题')
    """)
    qtbot.waitUntil(lambda: tree.topLevelItem(0).text(0) == "新标题")
    qtbot.waitUntil(lambda: page.sequence > 0 and not view.document.is_dirty, timeout=8000)
    saved = load_directory(view.document.path)
    assert "新标题" in saved.root.extension_pages["markdown"]["data"]["source"]


def test_edit_permission_follows_active_tab(window, qtbot):
    first = window.documents.active
    first.pages.open_page(first.engine.root_id, "markdown", create=True)
    a = opened(qtbot, window, first)
    insert(qtbot, a, "第一个标签")
    assert first.duplicate()
    second = window.documents.active
    assert second is not first
    b = opened(qtbot, window, second)
    assert b.editable and not a.editable
    assert second.pages.remove_button.isEnabled() and not first.pages.remove_button.isEnabled()
    assert "第一个标签" in script(qtbot, b, "document.querySelector('.ProseMirror').innerText")
    insert(qtbot, b, "第二个标签")
    window.documents.activate_view(first.id)
    qtbot.waitUntil(lambda: a.editable and not b.editable)
    assert first.pages.remove_button.isEnabled() and not second.pages.remove_button.isEnabled()
    assert "第二个标签" in script(qtbot, a, "document.querySelector('.ProseMirror').innerText")
    assert script(qtbot, a, "document.querySelector('.ProseMirror').isContentEditable")
    assert not script(qtbot, b, "document.querySelector('.ProseMirror').isContentEditable")
    window.application._set_read_only(True)
    assert not a.editable
    assert not first.pages.remove_button.isEnabled() and not second.pages.remove_button.isEnabled()
    window.documents.activate_view(second.id)
    window.documents.activate_view(first.id)
    assert not a.editable and not b.editable


@pytest.mark.parametrize("method", ["paste", "drop", "choose"])
def test_image_resource_roundtrip(window, qtbot, method):
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    if method == "choose":
        script(qtbot, page, """document.querySelector('[data-top-bar-item="image"]').click()""")
        qtbot.waitUntil(lambda: script(qtbot, page, "!!document.querySelector('input[type=file]')"))
    script(qtbot, page, """
        const dom = document.querySelector('.ProseMirror')
        dom.focus()
        const png = document.createElement('canvas')
        png.getContext('2d').fillRect(20, 10, 80, 40)
        const bytes = Uint8Array.from(atob(png.toDataURL().split(',')[1]), c => c.charCodeAt(0))
        const transfer = new DataTransfer()
        transfer.items.add(new File([bytes], '截图.png', {type: 'image/png'}))
        const options = {bubbles:true, cancelable:true, clientX:80, clientY:120}
        const method = '%s'
        if (method === 'choose') {
            const picker = document.querySelector('input[type=file]')
            picker.files = transfer.files
            picker.dispatchEvent(new Event('change', {bubbles:true}))
        } else {
            dom.dispatchEvent(method === 'paste'
                ? new ClipboardEvent('paste', {...options, clipboardData: transfer})
                : new DragEvent('drop', {...options, dataTransfer: transfer}))
        }
    """ % method)
    qtbot.waitUntil(lambda: bool(view.engine.document.assets), timeout=5000)
    assert view.document.save()
    saved = load_directory(view.document.path)
    data = saved.root.extension_pages["markdown"]["data"]
    key, = data["images"]
    assert "mindmap-asset:" + key in data["source"]
    assert "data:image" not in data["source"] and "blob:" not in data["source"]
    assert (view.document.path / "assets" / key).read_bytes() == saved.assets[key].data
    view.pages.close_page()
    view.pages.open_markdown(view.engine.root_id)
    restored = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: bool(script(qtbot, restored, "document.querySelector('.ProseMirror img')?.naturalWidth")))
    assert script(qtbot, restored, "document.querySelector('.ProseMirror img').naturalWidth") == 300


def test_keyboard_save_and_composition_guard(window, qtbot):
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    insert(qtbot, page, "手动保存")
    view.document.timer.setInterval(30000)
    qtbot.keyClick(page.web.focusProxy(), Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: page.sequence > 0 and not view.document.is_dirty)
    assert "手动保存" in load_directory(view.document.path).root.extension_pages["markdown"]["data"]["source"]
    script(qtbot, page, """document.querySelector('.ProseMirror').dispatchEvent(
        new CompositionEvent('compositionstart', {bubbles:true}))""")
    qtbot.waitUntil(lambda: view.is_composing)
    assert not view.prepare_input()
    view.pages.close_page()
    assert view.pages.page is page
    script(qtbot, page, """document.querySelector('.ProseMirror').dispatchEvent(
        new CompositionEvent('compositionend', {bubbles:true}))""")
    qtbot.waitUntil(lambda: not view.is_composing)
    view.pages.close_page()
    assert not view.pages.active
