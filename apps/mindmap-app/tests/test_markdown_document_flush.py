"""在实际标签操作中检查跨进程取稿次数、拒绝切换和最后按键的归属。"""

from mindmap_core.formats import load_directory
from PySide6.QtCore import Qt

from .markdown_helpers import opened, script
from .markdown_helpers import window as window


def test_sidebar_returns_to_canvas_with_one_snapshot(window, qtbot):
    """从正文点击收藏或灵感，只取一次草稿，目标就是原画布时也要退出正文。"""
    view = window.documents.active
    engine = view.engine
    submap = engine.create_submap(engine.add_child(engine.root_id, "收藏的导图"))
    view.canvas.set_submap_favorite(submap, True)
    idea = engine.add_inspiration("独立想法", position=(0, 0))
    for target, action in (
        ((submap, None), lambda: view.favorites.navigate_requested.emit(submap)),
        ((engine.inspiration_id, idea), lambda: view.inspiration.navigate_requested.emit(idea)),
        ((engine.inspiration_id, idea), lambda: view.inspiration.navigate_requested.emit(idea)),
    ):
        node = view.canvas.document_view.root_id
        assert view.pages.open_page(node, "markdown", create=True)
        page = opened(qtbot, window, view)
        requests = []
        page.bridge.requestSnapshot.connect(lambda request, *_: requests.append(request))
        qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
        action()
        assert view.current_page_key() == target
        assert len(requests) == 1
        assert engine.extension_page(node, "markdown")["data"]["source"].strip() == "x"


def test_immediate_save_keeps_every_keystroke(window, qtbot):
    """每次按键后立即保存并读盘，覆盖网页的修改通知还在途中的情况。"""
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    opened(qtbot, window, view)
    for count in range(1, 9):
        qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
        assert view.document.save()
        saved = load_directory(view.document.path).root.extension_pages["markdown"]["data"]["source"]
        assert saved.strip() == "x" * count


def test_one_snapshot_per_action_and_immediate_input(window, qtbot):
    """复制、切换、保存、历史返回和关闭都必须读取最后一键，并且只读取一次。"""
    first = window.documents.active
    node = first.engine.root_id
    path = first.document.path
    first.pages.open_page(node, "markdown", create=True)
    a = opened(qtbot, window, first)
    requests = []
    a.bridge.requestSnapshot.connect(lambda *_: requests.append("a"))

    def type_and_act(page, key, action):
        qtbot.waitUntil(lambda: script(qtbot, page, "document.activeElement.matches('.ProseMirror')"))
        requests.clear()
        qtbot.keyClick(window.windowHandle(), key)
        action()
        assert requests == ["a" if page is a else "b"]

    def source():
        return first.engine.extension_page(node, "markdown")["data"]["source"]

    type_and_act(a, Qt.Key.Key_A, first.duplicate)
    second = window.documents.active
    assert second is not first and "a" in source()
    b = opened(qtbot, window, second)
    b.bridge.requestSnapshot.connect(lambda *_: requests.append("b"))
    group, index = window.host.editor.find_token(first.id)
    bar = group.tabBar()
    position = bar.mapTo(window, bar.tabRect(index).center())
    type_and_act(b, Qt.Key.Key_B, lambda: qtbot.mouseClick(
        window.windowHandle(), Qt.MouseButton.LeftButton, pos=position))
    assert window.documents.active is first and "b" in source()
    type_and_act(a, Qt.Key.Key_C, first.document.save)
    assert "c" in load_directory(path).root.extension_pages["markdown"]["data"]["source"]
    type_and_act(a, Qt.Key.Key_D, lambda: first.navigate_page_history(forward=False))
    assert not first.pages.active and "d" in source()
    window.documents.activate_view(second.id)
    type_and_act(b, Qt.Key.Key_E, lambda: window.manager.close_documents([first.id, second.id]))
    assert not window.documents.views
    saved = load_directory(path).root.extension_pages["markdown"]["data"]["source"]
    assert sorted(saved.strip()) == list("abcde")


def test_failed_snapshot_blocks_transfer_without_retry(window, qtbot, monkeypatch):
    """取稿失败后不允许第二次取稿掩盖错误，也不能提前发出编辑权已移交的通知。"""
    first = window.documents.active
    assert first.duplicate()
    second = window.documents.active
    second.pages.open_page(second.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, second)
    calls, activations = [], []
    window.documents.active_changed.connect(activations.append)
    flush = page.flush_input

    def fail_once():
        calls.append(True)
        return len(calls) > 1 and flush()

    monkeypatch.setattr(page, "flush_input", fail_once)
    window.documents.activate_view(first.id)
    qtbot.waitUntil(lambda: window.manager.active_document_id == second.id)
    assert page.editable and window.documents.active is window.application.active_session is second
    assert len(calls) == 1 and not activations
    window.documents.activate_view(first.id)
    assert not page.editable and window.documents.active is first
    assert len(calls) == 2 and activations == [first]


def test_failed_close_does_not_reuse_snapshot_for_retry(window, qtbot, monkeypatch):
    """写盘失败时仍停留在原页，继续输入后再次关闭要重新获取本轮输入。"""
    view = window.documents.active
    path = view.document.path
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    requests = []
    page.bridge.requestSnapshot.connect(lambda request, *_: requests.append(request))
    qtbot.waitUntil(lambda: script(qtbot, page, "document.activeElement.matches('.ProseMirror')"))
    with monkeypatch.context() as fail:
        fail.setattr(view.files, "save_committed", lambda: False)
        qtbot.keyClick(window.windowHandle(), Qt.Key.Key_X)
        assert not window.manager.close_document(view.id)
    assert page.editable and len(requests) == 1
    qtbot.keyClick(window.windowHandle(), Qt.Key.Key_Y)
    assert window.manager.close_document(view.id)
    assert len(requests) == 2
    assert load_directory(path).root.extension_pages["markdown"]["data"]["source"].strip() == "xy"


def test_composition_and_upload_keep_document_active(window, qtbot):
    """网页尚有输入法候选或插图未完成时，不可转交编辑权、保存或关闭。"""
    first = window.documents.active
    assert first.duplicate()
    active = window.documents.active
    active.pages.open_page(active.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, active)
    for composing, uploading in ((True, False), (False, True)):
        page.bridge.busy(composing, uploading)
        try:
            assert not active.duplicate()
            assert not active.document.save()
            assert not window.manager.close_document(active.id)
            window.documents.activate_view(first.id)
            qtbot.waitUntil(lambda: window.manager.active_document_id == active.id)
            assert window.documents.active is window.application.active_session is active
            assert page.editable and len(window.documents.views) == 2
        finally:
            page.bridge.busy(False, False)
    window.documents.activate_view(first.id)
    assert window.documents.active is first and not page.editable
