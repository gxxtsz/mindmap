"""验证正文首帧、加载失败和版本变化时的取稿行为。"""

import json

import pytest
from mindmap_core.formats import load_directory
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
