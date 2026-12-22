"""验证正文首帧、加载失败和版本变化时的取稿行为。"""

import json

import pytest
from mindmap_core.formats import load_directory
from mindmap_qt_editor.markdown import editor
from PySide6.QtCore import Qt

from .markdown_helpers import opened, script
from .markdown_helpers import window as window


@pytest.mark.parametrize("source", ["", "没有标题的记录", "# 工作安排\n\n本周计划"])
def test_loading_covers_first_render_and_outline(window, qtbot, source):
    """初始状态不误报空大纲。提示撤下时能读正文，空稿也可以直接输入。"""
    view = window.documents.active
    root = view.engine.root_id
    view.engine.set_markdown_document(root, {"source": source, "images": []})
    view.pages.open_markdown(root)
    page = view.pages.page
    assert page.message.isVisible() and not page.outline.empty_label.isVisible()
    height = page.web.height()
    opened(qtbot, window, view)
    assert page.message.isHidden() and page.web.height() == height
    assert page.outline.empty_label.isVisible() == (not source.startswith("#"))
    assert page.outline.topLevelItemCount() == int(source.startswith("#"))
    assert script(qtbot, page, """
        !document.querySelector('#editor').classList.contains('loading') &&
        performance.getEntriesByName('first-contentful-paint').length > 0
    """)
    if source:
        assert source.splitlines()[-1] in script(qtbot, page, "document.querySelector('.ProseMirror').textContent")
    else:
        qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
        assert view.document.save()
        assert load_directory(view.document.path).root.extension_pages["markdown"]["data"]["source"].strip() == "x"


def test_failed_load_ignores_late_notifications_and_allows_reopen(window, qtbot):
    """加载故障后迟到的通道通知不能覆盖提示或把空稿写回原文。"""
    view = window.documents.active
    root = view.engine.root_id
    source = "# 保留原稿"
    view.engine.set_markdown_document(root, {"source": source, "images": []})
    view.pages.open_markdown(root)
    page = view.pages.page
    page._loaded(False)
    page.bridge.ready()
    page.bridge.rendered(page.epoch)
    assert not page.ready and page.message.isVisible() and "失败" in page.message.text()
    qtbot.mouseClick(view.pages.navigation.back_button, Qt.MouseButton.LeftButton)
    view.pages.open_markdown(root)
    restored = opened(qtbot, window, view)
    assert script(qtbot, restored, "document.querySelector('h1').textContent") == "保留原稿"


@pytest.mark.parametrize(("startup", "reason"), [
    ("host.ready()", "版本不匹配"),
    ("host.ready(999)", "版本不匹配"),
    ("", "启动超时"),
])
def test_incompatible_or_silent_editor_allows_navigation_and_exit(
    window, qtbot, monkeypatch, tmp_path, startup, reason,
):
    """还原旧脚本的无参通知，以及 HTML 加载成功后脚本未启动的情况。"""
    index = tmp_path / "index.html"
    index.write_text(f"""
        <script src="qrc:///qtwebchannel/qwebchannel.js"></script>
        <script>
        new QWebChannel(qt.webChannelTransport, channel => {{
            const host = channel.objects.host
            {startup}
        }})
        </script>
    """, encoding="utf-8")
    monkeypatch.setattr(editor, "_INDEX", index)
    if not startup:
        monkeypatch.setattr(editor, "_STARTUP_TIMEOUT_MS", 100)
    view = window.documents.active
    engine = view.engine
    root = engine.root_id
    path = view.document.path
    submap = engine.create_submap(engine.add_child(root, "收藏的导图"))
    view.canvas.set_submap_favorite(submap, True)
    data = {"source": "# 保留原稿", "images": []}
    engine.set_markdown_document(root, data)
    assert view.document.save()
    requests = []

    def open_failed_page():
        view.pages.open_markdown(root)
        page = view.pages.page
        page.bridge.requestSnapshot.connect(lambda *args: requests.append(args))
        qtbot.waitUntil(lambda: reason in page.message.text(), timeout=5000)
        page.bridge.ready(editor._EDITOR_PROTOCOL)
        page.bridge.busy(True, True)
        assert not page.ready and page.epoch == 0 and page.message.isVisible()
        assert not page.is_composing and not page.uploading and not page.web.isEnabled()

    open_failed_page()
    view.favorites.navigate_requested.emit(submap)
    assert view.current_page_key() == (submap, None)
    open_failed_page()
    assert window.close()
    assert not requests
    assert load_directory(path).root.extension_pages["markdown"]["data"] == data


def test_failed_snapshot_reports_the_reason_and_preserves_input(window, qtbot):
    """正常握手后仍须保护最后一次按键。失败提示应保留取稿原因，重试后才能退出。"""
    view = window.documents.active
    root = view.engine.root_id
    path = view.document.path
    view.pages.open_page(root, "markdown", create=True)
    page = opened(qtbot, window, view)

    def refuse(request, *_):
        page.bridge.snapshotReady(request, "")

    page.bridge.requestSnapshot.connect(refuse)
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
    view.pages.navigation.navigate_requested.emit(None, root)
    assert view.pages.page is page and not page.is_composing
    assert "无法读取 Markdown 草稿" in window.status.currentMessage()
    assert not window.close()
    page.bridge.requestSnapshot.disconnect(refuse)
    assert window.close()
    assert load_directory(path).root.extension_pages["markdown"]["data"]["source"].strip() == "x"


def test_snapshot_only_omits_confirmed_content(window, qtbot, monkeypatch):
    """复用已提交正文仍确认滚动位置和选区。新输入或版本不符时必须携带全文。"""
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    drafts = []
    commit = page.commit

    def record(payload):
        drafts.append(json.loads(payload))
        return commit(payload)

    monkeypatch.setattr(page, "commit", record)
    assert page.flush_input()
    assert set(drafts[-1]) == {"epoch", "sequence", "scroll", "selection"}
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
    assert page.flush_input()
    assert drafts[-1]["source"].strip() == "x" and drafts[-1]["images"] == []
    qtbot.wait(250)
    assert len(drafts) == 2
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_Left)
    assert page.flush_input()
    assert "source" not in drafts[-1] and drafts[-1]["selection"] == [1, 1]
    other = script(qtbot, page, f"window.mindmap.snapshot({page.epoch - 1}, {page.sequence})")
    assert json.loads(other)["source"].strip() == "x"
