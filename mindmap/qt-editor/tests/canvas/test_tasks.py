"""通过画布菜单和真实视口点击验证任务选区、只读和各类节点的交互。"""

import pytest
from mindmap_core import GraphEdge, GraphGroup, GraphNode, MindMapEngine, MindMapError, NodeGraph
from mindmap_core.models import SVG_MEDIA_TYPE
from mindmap_core.node_pages import graph_page_id
from mindmap_qt_editor.canvas import MindMapWidget
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QApplication, QMenu

_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80">'
        b'<rect width="120" height="80" fill="#02866a"/></svg>')


@pytest.fixture
def canvas(qtbot):
    widget = MindMapWidget(MindMapEngine(), toolbar=False)
    qtbot.addWidget(widget)
    widget.resize(1000, 720)
    widget.show()
    QApplication.processEvents()
    yield widget
    widget.finish_edit(commit=False)
    widget.dispose()


def _menu(canvas, qtbot, key, label):
    """在当前节点正文上按右键，通过实际菜单几何点击命令，返回菜单显示的全部文本。"""
    item = canvas.node_items[key]
    point = canvas.view.mapFromScene(item.sceneBoundingRect().center())
    labels = []

    def choose():
        menu = QApplication.activePopupWidget()
        if not isinstance(menu, QMenu):
            return
        labels.extend(action.text() for action in menu.actions() if action.isEnabled())
        action = next((a for a in menu.actions() if a.text() == label and a.isEnabled()), None)
        if action is None:
            menu.close()
        else:
            qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())

    QTimer.singleShot(0, choose)
    qtbot.mouseClick(canvas.view.viewport(), Qt.MouseButton.RightButton, pos=point)
    assert labels and (label is None or label in labels)
    return labels


def _click(canvas, qtbot, key):
    item = canvas.node_items[key]
    rect = item.visual.task_control_rect()
    assert not rect.isEmpty()
    point = canvas.view.mapFromScene(item.mapToScene(rect.center()))
    assert canvas.view.itemAt(point) is item
    canvas.view.update_cursor(point)
    if canvas.editable:
        assert canvas.view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    qtbot.mouseClick(canvas.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    QApplication.processEvents()


def _states(canvas, *keys):
    return [canvas.node_items[key].visual.task_checked for key in keys]


def test_menu_mixed_selection_single_click_and_undo(canvas, qtbot):
    engine = canvas.engine
    first, second, plain = keys = [engine.add_child(engine.root_id, name) for name in ("生成安装包", "验证", "说明")]
    canvas.select_nodes([first, second])
    _menu(canvas, qtbot, first, "设为待办")
    assert _states(canvas, *keys) == [False, False, None]
    assert engine.undo() and _states(canvas, *keys) == [None, None, None]
    assert engine.redo()
    canvas.select_nodes(keys)
    _click(canvas, qtbot, second)
    assert _states(canvas, *keys) == [False, True, None]
    assert canvas.selected_node_ids() == keys and not canvas.is_editing
    labels = _menu(canvas, qtbot, first, "全部勾选")
    assert {"设为待办", "全部勾选", "全部取消勾选", "移除待办"} <= set(labels)
    assert _states(canvas, *keys) == [True, True, None]
    _menu(canvas, qtbot, plain, "全部取消勾选")
    assert _states(canvas, *keys) == [False, False, None]
    assert engine.undo() and _states(canvas, *keys) == [True, True, None]
    canvas.select_nodes(keys)
    _menu(canvas, qtbot, first, "设为待办")
    assert _states(canvas, *keys) == [True, True, False]
    _menu(canvas, qtbot, second, "移除待办")
    assert _states(canvas, *keys) == [None, None, None]
    assert engine.undo() and _states(canvas, *keys) == [True, True, False]


def test_unchecked_parent_menu_clears_hidden_children_and_read_only_cannot_edit(canvas, qtbot):
    engine, parent = canvas.engine, canvas.engine.root_id
    first, second = [engine.add_child(parent, name) for name in ("检查节点链接", "验证 PDF 导出")]
    engine.set_node_tasks([parent, first, second], "add")
    _click(canvas, qtbot, parent)
    assert _states(canvas, parent, first, second) == [True, True, True]
    _click(canvas, qtbot, second)
    assert _states(canvas, parent, first, second) == [False, True, False]
    engine.set_expanded(parent, False)
    _menu(canvas, qtbot, parent, "全部取消勾选")
    assert not engine.get_node(first).task_checked and not engine.get_node(parent).expanded
    canvas.set_editable(False)
    before = engine.revision
    _click(canvas, qtbot, parent)
    labels = _menu(canvas, qtbot, parent, None)
    assert not {"设为待办", "全部勾选", "全部取消勾选", "移除待办"}.intersection(labels)
    with pytest.raises(MindMapError, match="只读"):
        canvas.toggle_node_task(parent)
    assert engine.revision == before and _states(canvas, parent) == [False]


@pytest.mark.parametrize("kind", ["submap", "detail", "inspiration"])
def test_other_canvas_tasks_sync_to_a_second_view_without_stealing_selection(canvas, qtbot, kind):
    engine = canvas.engine
    if kind == "inspiration":
        page = engine.inspiration_id
        key = engine.add_inspiration("清单", position=(10, 10))
    else:
        page = (engine.create_detail_page if kind == "detail" else engine.create_submap)(engine.root_id)
        key = engine.page_document(page).root_id
    child = engine.add_child(key, "子任务")
    other = MindMapWidget(engine, toolbar=False)
    qtbot.addWidget(other)
    try:
        for view in (canvas, other):
            view.shared_views = True
            view.navigate_to(page, key)
        QApplication.processEvents()
        other.select_nodes([child])
        canvas.select_nodes([key, child])
        _menu(canvas, qtbot, key, "设为待办")
        _click(canvas, qtbot, child)
        assert _states(canvas, key, child) == _states(other, key, child) == [True, True]
        assert other.selected_node_ids() == [child] and other.current_page_id == page
        assert engine.get_node(engine.root_id).task_checked is None
    finally:
        other.dispose()


def test_group_task_ignores_nested_members_edges_and_survives_ungroup(canvas, qtbot):
    engine, owner = canvas.engine, canvas.engine.root_id
    keys = ["g", "inner", "member", "peer", "plain"]
    edge = GraphEdge("g", "peer")
    engine.set_node_graph(owner, NodeGraph(
        tuple(GraphNode(key, key) for key in keys), (edge,),
        groups=(GraphGroup("g", ("inner",)), GraphGroup("inner", ("member",))),
    ))
    canvas.navigate_to(graph_page_id(owner))
    QApplication.processEvents()
    canvas.fit_to_view()
    canvas.select_nodes(keys[:-1])
    _menu(canvas, qtbot, "g", "设为待办")
    _click(canvas, qtbot, "g")
    assert _states(canvas, *keys) == [True, False, False, False, None]
    assert set(canvas.selected_node_ids()) == set(keys[:-1])
    canvas.select_nodes(["inner", "peer", "plain"])
    canvas.view.graph_edge_edit.select_edge(edge, toggle=True)
    _menu(canvas, qtbot, "peer", "全部勾选")
    assert _states(canvas, *keys) == [True, True, False, True, None]
    assert canvas.graph.edges == (edge,)
    assert engine.undo() and _states(canvas, *keys) == [True, False, False, False, None]
    assert engine.redo()
    canvas.select_nodes(["inner"])
    canvas.ungroup_graph_node()
    assert "inner" not in canvas.graph_group_items
    assert _states(canvas, "inner", "member") == [True, False]


@pytest.mark.parametrize("graph", [False, True])
def test_picture_task_does_not_cover_image_controls_or_break_resize(canvas, qtbot, graph):
    engine, root = canvas.engine, canvas.engine.root_id
    if graph:
        engine.set_node_graph(root, NodeGraph((GraphNode("a", "起点"),)))
        key = engine.add_graph_image_node(root, "a", _SVG, width=120)
        canvas.navigate_to(graph_page_id(root))
    else:
        key = engine.add_image_child(root, _SVG, SVG_MEDIA_TYPE, width=120)
    engine.set_node_attachment(key, ("原图.svg", _SVG), graph_owner_id=root if graph else None)
    QApplication.processEvents()
    canvas.view.centerOn(canvas.node_items[key])
    _menu(canvas, qtbot, key, "设为待办")
    visual = canvas.node_items[key].visual
    area = visual.task_control_rect()
    assert not area.intersects(visual.image_rect) and not area.intersects(visual.page_control_rect("attachment"))
    assert visual.image_rect.width() == 120
    _click(canvas, qtbot, key)
    assert _states(canvas, key) == [True]
    resize = canvas.view.image_resize
    corner = resize._viewport_rect().bottomRight().toPoint()
    handle = resize.hit_test(corner)
    assert handle is not None
    resize.begin(handle, corner)
    resize.finish(corner + QPoint(30, 20))
    assert canvas.node_items[key].visual.image_rect.width() > 120
    _menu(canvas, qtbot, key, "移除待办")
    assert canvas.document_view.nodes[key].attachment and _states(canvas, key) == [None]


def test_editing_fixed_width_task_and_stale_menu_target(canvas, qtbot):
    engine, key = canvas.engine, canvas.engine.root_id
    child = engine.add_child(key, "第二项")
    engine.update_node(key, style={"fixed_width": 160}, hyperlink="https://example.org")
    engine.set_node_tasks([key], "add")
    visual = canvas.node_items[key].visual
    assert visual.task_control_rect().right() < visual.text_position.x()
    assert visual.page_control_rect("hyperlink").left() > visual.text_position.x() + 160
    canvas.begin_edit(key)
    canvas.editor.setPlainText("更新正文")
    assert canvas.editor.preview_visual.width == visual.width
    canvas.finish_edit(commit=True)
    assert engine.get_node(key).text == "更新正文" and _states(canvas, key) == [False]
    canvas.select_nodes([key])
    menu = QMenu(canvas)
    canvas._add_task_menu_actions(menu)
    canvas.select_nodes([child])
    with qtbot.waitSignal(canvas.error_occurred):
        next(action for action in menu.actions() if action.text() == "全部勾选").trigger()
    assert _states(canvas, key, child) == [False, None]
