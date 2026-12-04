"""通过实际链接对话框、画布命中和原生剪贴板验证节点链接。"""

from pathlib import Path

import pytest
from mindmap_core import GraphGroup, GraphNode, NodeGraph
from mindmap_core.formats import load_directory, save_directory
from mindmap_core.models import SVG_MEDIA_TYPE
from mindmap_qt_editor.canvas import MindMapWidget
from mindmap_qt_editor.canvas import attachments as attachment_actions
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QLineEdit

URL = "https://example.com/docs?mode=compact#quickstart"
UPDATED_URL = "https://example.org/new"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 48"><rect width="80" height="48"/></svg>'


@pytest.fixture
def canvas(qtbot):
    widget = MindMapWidget(toolbar=False)
    qtbot.addWidget(widget)
    widget.resize(820, 570)
    widget.show()
    QApplication.processEvents()
    yield widget
    widget.dispose()


def run_link_dialog(canvas, interact):
    action = canvas.action("edit_hyperlink")
    assert action.isVisible() and action.isEnabled()
    invoked = []

    def interact_with_dialog():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, QDialog)
        invoked.append(dialog)
        try:
            field = dialog.findChild(QLineEdit, "node_hyperlink_input")
            buttons = dialog.findChild(QDialogButtonBox)
            save = buttons.button(QDialogButtonBox.StandardButton.Ok)
            error = dialog.findChild(QLabel, "node_hyperlink_error")
            interact(field, save, error)
        finally:
            # 回归导致保存未关闭对话框时，仍结束事件循环并交还测试控制权。
            if dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(0, interact_with_dialog)
    action.trigger()
    assert invoked


def enter_link(canvas, value, *, previous=""):
    def save_link(field, save, _error):
        assert field.text() == previous
        field.setText(value)
        save.click()

    run_link_dialog(canvas, save_link)


def click_control(canvas, qtbot, control):
    canvas.view.centerOn(control.node_item)
    position = canvas.view.mapFromScene(control.mapToScene(control.boundingRect().center()))
    assert canvas.view.itemAt(position) is control
    qtbot.mouseClick(canvas.view.viewport(), Qt.MouseButton.LeftButton, pos=position)


@pytest.mark.parametrize("graph", [False, True], ids=["树", "图"])
def test_node_hyperlink_menu_click_history_and_native_copy(canvas, qtbot, monkeypatch, tmp_path, graph):
    engine = canvas.engine
    owner = engine.root_id
    if graph:
        key = "linked"
        other_key = "other"
        engine.set_node_graph(owner, NodeGraph((GraphNode(key, "带链接的节点"), GraphNode(other_key, "另一个节点"))))
        canvas.open_node_graph(owner)
    else:
        key = engine.add_child(owner, "带链接的节点")
        other_key = owner
    canvas.select_nodes([key])
    assert any("edit_hyperlink" in keys for _, keys in canvas._context_menu_groups(False))
    assert not canvas.action("hyperlink").isEnabled()
    revision = engine.revision

    enter_link(canvas, f"  {URL}  ")
    assert canvas.document_view.nodes[key].hyperlink == URL
    assert engine.revision == revision + 1

    def cancel_link(field, _save, _error):
        assert field.text() == URL
        field.setText(UPDATED_URL)
        buttons = field.window().findChild(QDialogButtonBox)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).click()

    run_link_dialog(canvas, cancel_link)
    assert canvas.document_view.nodes[key].hyperlink == URL
    assert engine.revision == revision + 1
    enter_link(canvas, UPDATED_URL, previous=URL)
    assert canvas.document_view.nodes[key].hyperlink == UPDATED_URL
    assert engine.revision == revision + 2
    enter_link(canvas, UPDATED_URL, previous=UPDATED_URL)
    assert engine.revision == revision + 2

    def open_url(url):
        opened.append(url)
        return True

    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", open_url)
    canvas.set_editable(False)
    assert not canvas.action("edit_hyperlink").isEnabled() and not canvas.action("remove_hyperlink").isEnabled()
    assert canvas.action("hyperlink").isEnabled()
    canvas.action("hyperlink").trigger()
    assert opened == [QUrl(UPDATED_URL)]
    canvas.select_nodes([other_key])
    control = canvas.node_items[key].hyperlink_control
    assert control.kind == "hyperlink" and control.can_activate()
    assert UPDATED_URL in control.toolTip()
    click_control(canvas, qtbot, control)
    assert opened == [QUrl(UPDATED_URL), QUrl(UPDATED_URL)]
    assert canvas.selected_node_ids() == [other_key]
    assert engine.revision == revision + 2

    canvas.set_editable(True)
    canvas.select_nodes([key])
    canvas.action("remove_hyperlink").trigger()
    assert not canvas.document_view.nodes[key].hyperlink
    control = canvas.node_items[key].hyperlink_control
    assert control is None or not control.isVisible()
    assert engine.undo() and canvas.document_view.nodes[key].hyperlink == UPDATED_URL
    assert engine.redo() and not canvas.document_view.nodes[key].hyperlink
    assert engine.undo() and canvas.document_view.nodes[key].hyperlink == UPDATED_URL

    path = tmp_path / "节点链接"
    save_directory(engine.document, path)
    loaded = load_directory(path)
    assert loaded.page_view(canvas.current_page_id).nodes[key].hyperlink == UPDATED_URL

    target = MindMapWidget(toolbar=False)
    qtbot.addWidget(target)
    try:
        if graph:
            target.open_node_graph(target.engine.root_id, create=True)
        canvas.select_nodes([key])
        canvas.copy()
        [pasted] = target.paste()
        assert target.document_view.nodes[pasted].hyperlink == UPDATED_URL
    finally:
        target.dispose()


def test_link_dialog_keeps_invalid_draft_and_refuses_stale_link(canvas):
    engine = canvas.engine
    key = engine.root_id
    canvas.select_nodes([key])
    engine.update_node(key, hyperlink=URL)
    revision = engine.revision

    def try_invalid(field, save, error):
        assert field.text() == URL
        for invalid in ("", "https://", "example.com", "javascript:alert(1)", "mailto:hello@example.com"):
            field.setText(invalid)
            save.click()
            assert error.isVisible() and "完整网址" in error.text()
            assert field.text() == invalid
            assert engine.get_node(key).hyperlink == URL and engine.revision == revision

    run_link_dialog(canvas, try_invalid)

    def try_stale(field, save, error):
        field.setText("https://example.net/local-draft")
        engine.update_node(key, hyperlink=UPDATED_URL)
        save.click()
        assert error.isVisible() and "已变化" in error.text()
        assert field.text() == "https://example.net/local-draft"

    run_link_dialog(canvas, try_stale)
    assert engine.get_node(key).hyperlink == UPDATED_URL and engine.revision == revision + 1


def test_group_title_keeps_link_after_ungroup(canvas, qtbot, monkeypatch):
    engine = canvas.engine
    engine.set_node_graph(engine.root_id, NodeGraph(
        (GraphNode("team", "组标题"), GraphNode("member", "成员")),
        groups=(GraphGroup("team", ("member",)),),
    ))
    canvas.open_node_graph(engine.root_id)
    canvas.select_nodes(["team"])
    assert any("edit_hyperlink" in keys for _, keys in canvas._context_menu_groups(False))
    enter_link(canvas, URL)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    click_control(canvas, qtbot, canvas.node_items["team"].hyperlink_control)
    assert opened == [QUrl(URL)]

    canvas.ungroup_graph_node()
    assert not canvas.graph.groups
    assert canvas.document_view.nodes["team"].hyperlink == URL
    assert canvas.node_items["team"].hyperlink_control.isVisible()


@pytest.mark.parametrize("graph", [False, True], ids=["树", "图"])
def test_image_link_hit_is_separate_from_paperclip(canvas, qtbot, monkeypatch, graph):
    engine = canvas.engine
    owner = engine.root_id
    if graph:
        engine.set_node_graph(owner, NodeGraph((GraphNode("start", "起点"),)))
        canvas.open_node_graph(owner)
        key = engine.add_graph_image_node(owner, "start", SVG, width=32)
    else:
        key = engine.add_image_child(owner, SVG, SVG_MEDIA_TYPE, width=32)
    engine.set_node_attachment(key, ("图片说明.txt", b"attachment"), graph_owner_id=owner if graph else None)
    canvas.select_nodes([key])
    enter_link(canvas, URL)
    item = canvas.node_items[key]
    hyperlink, attachment = item.hyperlink_control, item.attachment_control
    assert hyperlink.can_activate() and attachment.can_activate()
    assert not hyperlink.sceneBoundingRect().intersects(attachment.sceneBoundingRect())

    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    monkeypatch.setattr(attachment_actions, "_opened_attachment_directories", [])
    click_control(canvas, qtbot, hyperlink)
    assert opened == [QUrl(URL)]
    click_control(canvas, qtbot, attachment)
    file_url = opened[1]
    assert file_url.isLocalFile()
    assert Path(file_url.toLocalFile()).read_bytes() == b"attachment"


def test_link_open_handles_legacy_mailto_and_reports_system_rejection(canvas, qtbot, monkeypatch):
    key = canvas.engine.root_id
    address = "mailto:hello@example.com?subject=Old link"
    canvas.engine.update_node(key, hyperlink=address)
    canvas.select_nodes([key])
    opened, errors = [], []
    canvas.error_occurred.connect(errors.append)
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or False)
    click_control(canvas, qtbot, canvas.node_items[key].hyperlink_control)
    assert opened == [QUrl(address)]
    assert errors == ["无法打开网页链接"]
