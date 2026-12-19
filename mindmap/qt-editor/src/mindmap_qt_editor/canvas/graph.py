"""图页的读模型、编辑命令和临时预览，操作都落在当前思维导图画布上。"""

from collections.abc import Iterable, Mapping
from dataclasses import replace

from mindmap_core import GraphEdge, GraphGroup, GraphNode, MindMapError, NodeGraph
from mindmap_core.formats import decode_document
from mindmap_core.formats.graph import format_graph_text, parse_graph_text
from mindmap_core.geometry import Point
from mindmap_core.graph import available_graph_group_ids, graph_edge_in_scope
from mindmap_core.layouts.graph import build_graph_layout, graph_layout, layout_group_members
from mindmap_core.node_pages import GRAPH_PAGE_TYPE, graph_page_id, parse_graph_page_id
from mindmap_qt_render.graph_groups import GraphGroupItem
from mindmap_qt_render.rendering import BranchItem
from PySide6.QtCore import QMimeData, QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QAction, QKeySequence, QPainterPathStroker
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
)

from .clipboard import GRAPH_CLIPBOARD_MIME, node_clipboard_format, write_node_clipboard
from .interactions import document_interaction
from .items import NodeItem

_TREE_ACTIONS = (
    "properties", "branch_style", "insert_parent", "move_up", "move_down", "fold", "expand_all",
    "collapse_all", "image", "image_url", "remove_image", "add_inspiration",
    "move_to_inspiration", "attach_inspirations", "group_inspirations", "create_submap",
    "convert_descendants_to_submap", "convert_submap_to_descendants",
    "set_page_reference", "open_page_reference", "clear_page_reference",
)
_GRAPH_ACTIONS = ("graph_text", "graph_add_edge", "graph_auto_layout", "graph_remove")
_GRAPH_NODE_PAGE_ACTIONS = (
    "create_detail_page", "enter_detail_page", "delete_detail_page",
    "create_submap", "enter_submap", "favorite_submap", "delete_submap", "node_graph",
)
_HYPERLINK_MENU = ("网页链接", ("edit_hyperlink", "hyperlink", "remove_hyperlink"))


def _unused_node_ids(nodes, count):
    """按顺序分配易于阅读的局部标识，批量粘贴时一次避开已有标识。"""
    used = {node.id for node in nodes}
    keys = []
    index = 0
    while len(keys) < count:
        index += 1
        key = f"n{index}"
        if key not in used:
            keys.append(key)
    return keys


def _can_group_nodes(graph: NodeGraph, node_ids: Iterable[str]) -> bool:
    """在同一个父层选中至少两个节点时可以创建分组，组节点也能参与。"""
    keys = set(node_ids)
    parents = graph.parent_groups()
    return (len(keys) >= 2 and keys <= {node.id for node in graph.nodes}
            and len({parents.get(key) for key in keys}) == 1)


class _GraphTextEditor(QPlainTextEdit):
    """记录输入法候选，让显式应用按钮只提交用户已确认的文本。"""

    composing = False

    def inputMethodEvent(self, event):
        self.composing = bool(event.preeditString())
        super().inputMethodEvent(event)

    def source_text(self) -> str:
        """从 Qt 的各段落取原文，保留标题中的空格和分隔符，并恢复实际换行。"""
        lines = []
        block = self.document().firstBlock()
        while block.isValid():
            lines.append(block.text())
            block = block.next()
        return "\n".join(lines)


class GraphCanvasMixin:
    """图页只提供数据、几何和命令，节点图元、编辑器与视口归 MindMapWidget。"""

    @property
    def graph(self) -> NodeGraph | None:
        """只读借用活动图页的正式快照；树页返回 None，修改通过引擎命令提交。"""
        return getattr(self._document, "graph", None)

    @property
    def graph_edge_selection_count(self) -> int:
        """返回当前图页明确选中的连线数，供宿主更新状态栏。

        节点选择产生的高亮不计入。查询只借用本标签的选择集合，树页返回 0，
        不读取引擎快照、不更改选择或保存状态。仅在画布所属 GUI 线程读取。
        """
        return len(self._selected_edges) if self.graph is not None else 0

    def _calculate_graph_layout(self, sizes, *, graph: NodeGraph | None = None, color: str | None = None):
        """在自动布局上应用手动坐标，返回节点、连线、组框和完整范围。

        画布默认使用活动图和文档颜色。导出及候选操作可提供独立快照及其连线颜色，
        sizes 须按该快照测量。调用仅刷新自动布局缓存，在 GUI 线程执行。
        """
        graph = self.graph if graph is None else graph
        return graph_layout(graph, self._automatic_graph_layout(sizes, graph, color=color))

    def _automatic_graph_layout(self, sizes, graph: NodeGraph, *, color: str | None = None):
        """按尺寸、拓扑、分组及标题复用分层结果，也可试算待提交的分组变更。"""
        color = self._document.theme.accent if color is None else color
        if graph.groups:
            sizes = {node.id: sizes[node.id] for node in graph.nodes}
        key = (tuple(sizes.items()), graph.edges, graph.groups, color)
        if self._graph_layout_cache is None or self._graph_layout_cache[0] != key:
            automatic = build_graph_layout(dict(sizes), graph.edges, color=color, groups=graph.groups)
            self._graph_layout_cache = key, automatic
        return self._graph_layout_cache[1]

    def _keep_graph_placement(self, graph: NodeGraph, placed: Mapping[str, Point] | None = None) -> NodeGraph:
        """按当前正式画布保留现有节点坐标，可用 placed 为拖动节点指定提交位置。

        创建组、改归属或调框时固定画布位置，避免自动分层改变其他节点的摆放。
        新创建的组标题由组内内容推导位置。DOT 重排可清除这些坐标。
        """
        ids = {node.id for node in graph.nodes}
        positions = {key: (rect.x, rect.y) for key, rect in self.layout_result.nodes.items() if key in ids}
        if placed:
            positions.update(placed)
        return replace(graph, positions=positions)

    def _update_graph_actions(self, editing):
        """两种页面共用动作和快捷键，图页按局部选择与只读状态调整权限。"""
        graph = self.graph
        in_graph = graph is not None
        actions = self._actions
        # 无需改写树动作的可见性。图菜单只取图页支持的动作，禁用树动作以停用快捷键。
        actions["add_child"].setText("添加节点" if in_graph else "添加子节点")
        actions["add_sibling"].setText("添加节点" if in_graph else "添加同级节点")
        can_edit = self.editable and not editing
        for key in _GRAPH_ACTIONS:
            actions[key].setVisible(in_graph)
            actions[key].setEnabled(in_graph and not editing and (
                key == "graph_text" or can_edit and (key == "graph_remove" or bool(graph.nodes))))
        create_group = actions["graph_create_group"]
        group_selection = in_graph and self.selection_count >= 2
        top_layout = actions["graph_layout_top_level"]
        top_layout.setVisible(in_graph)
        top_layout.setEnabled(bool(in_graph and can_edit and len(graph.top_level_ids()) >= 2))
        create_group.setVisible(group_selection)
        create_group.setEnabled(bool(group_selection and can_edit and _can_group_nodes(graph, self.selected_node_ids())))
        group = (next((item for item in graph.groups if item.id == self.current_node_id()), None)
                 if in_graph and self.selection_count == 1 else None)
        actions["edit"].setText("重命名组" if group is not None else "编辑文字")
        for name, shortcut in (("graph_create_group", "Ctrl+G"), ("graph_ungroup", "Ctrl+Shift+G")):
            if bool(actions[name].shortcuts()) != in_graph:
                actions[name].setShortcuts([QKeySequence(shortcut)] if in_graph else [])
        for name in ("graph_layout_group", "graph_add_member", "graph_delete_group"):
            actions[name].setVisible(group is not None)
            actions[name].setEnabled(bool(group and can_edit and (name != "graph_layout_group" or group.member_ids)))
        actions["graph_ungroup"].setVisible(group is not None)
        actions["graph_ungroup"].setEnabled(group is not None and can_edit)
        actions["graph_reset_group_size"].setVisible(group is not None)
        actions["graph_reset_group_size"].setEnabled(group is not None and can_edit and group.min_size is not None)
        action = actions["node_graph"]
        node = self._document.nodes.get(self.current_node_id())
        eligible = self.selection_count == 1 and node is not None and not node.is_image_node
        allowed = self.engine.can_create_node_pages(self.current_page_id)
        existing = eligible and GRAPH_PAGE_TYPE in node.extension_pages
        action.setText("打开图" if existing else "添加图")
        action.setVisible(bool(existing or (allowed and not (node and node.is_image_node) and (not in_graph or eligible))))
        action.setEnabled(bool(eligible and not editing and (existing or (allowed and self.editable))))
        if not in_graph:
            return
        for key in _TREE_ACTIONS:
            actions[key].setEnabled(False)
        self._update_node_page_actions(node if eligible else None, editing, creation_allowed=allowed,
                                       show_creation=eligible, detail_page=node.detail_page_id if eligible else None)
        actions["edit"].setEnabled(bool(self.selection_count and can_edit and node and not node.is_image_node))
        for key in ("cut", "copy"):
            actions[key].setEnabled(bool(self.selection_count and not editing and (key == "copy" or self.editable)))
        actions["delete"].setEnabled(bool(can_edit and (self.selection_count or self.graph_edge_selection_count)))

    def _graph_context_menu_groups(self, on_canvas, node_id=None):
        """组菜单优先展示局部操作，多选菜单首先提供编组。"""
        if not on_canvas and self._actions["graph_ungroup"].isVisible():
            edit_actions = ("graph_ungroup", "cut", "copy", "paste")
            if self._selected_edges:
                edit_actions += ("delete",)
            return [("", ("graph_layout_group", "graph_add_member", "edit", "favorite_node", "graph_reset_group_size")),
                    ("", edit_actions), ("页面", _GRAPH_NODE_PAGE_ACTIONS), _HYPERLINK_MENU,
                    ("", ("remove_attachment",)), ("", ("undo", "redo")), ("", ("graph_delete_group",))]
        add_node = "add_sibling" if on_canvas else "add_child"
        if node_id is None and self.selection_count == 1:
            node_id = self.current_node_id()
        at_top = on_canvas or (node_id is not None and node_id not in self.graph.parent_groups())
        layout_actions = ("graph_layout_top_level", "graph_auto_layout") if at_top else ("graph_auto_layout",)
        groups = [("", (add_node, "graph_add_edge", "graph_text", *layout_actions))]
        if not on_canvas:
            groups.append(("", ("edit", "toggle_text_format", "reset_node_width", "favorite_node", "cut", "copy",
                                "paste", "delete")))
            if self.selection_count >= 2:
                groups.insert(0, ("", ("graph_create_group",)))
            if self.selection_count == 1:
                groups.extend((("页面", _GRAPH_NODE_PAGE_ACTIONS), _HYPERLINK_MENU, ("", ("remove_attachment",))))
        else:
            groups.append(("", ("paste", "fit", "center", "reset_zoom", "zoom_in", "zoom_out")))
        return [*groups, ("", ("undo", "redo", "graph_remove"))]

    def graph_node_page_actions(self) -> tuple[QAction, ...]:
        """借用当前图节点可见的附页动作，树页和无有效选择时返回空元组。

        动作由画布持有，供宿主在 GUI 线程组装编辑菜单。启用状态随只读、编辑及
        附页变化同步；宿主无需重新注册回调。
        """
        if self.graph is None:
            return ()
        return tuple(self._actions[key] for key in _GRAPH_NODE_PAGE_ACTIONS if self._actions[key].isVisible())

    @document_interaction
    def open_node_graph(self, node_id: str | None = None, *, create=False) -> None:
        """打开文字节点拥有的图；create 为真时允许在节点尚无图时创建并进入。

        当前图中的 node_id 使用局部标识，树页中的显式参数使用文档标识。
        详情页只可打开已有旧图，只读及输入法规则沿用普通页面导航。
        """
        if node_id is None and self.selection_count != 1:
            raise MindMapError("请先选择一个文字节点")
        key = self.current_node_id() if node_id is None else node_id
        target = self._graph_target() if self.graph is not None else None
        if target is not None:
            owner = self.engine.graph_node_document_id(target[1], key)
        else:
            owner = key
        existing = owner is not None and self._book_document.has_page(graph_page_id(owner))
        if not existing:
            if not create:
                raise MindMapError("该节点没有图")
            self._ensure_editable()
            source_page = graph_page_id(target[1]) if target is not None else self.engine.node_page_id(owner)
            if not self.engine.can_create_node_pages(source_page):
                raise MindMapError("详情页内及其中的旧图不能创建图")
        self._prepare_page_navigation()
        if target is not None:
            self._read_active_graph(target)
            owner = self.engine.graph_node_document_id(target[1], key)
        if owner is None or not self._book_document.has_page(graph_page_id(owner)):
            self._ensure_editable()
            if not create:
                raise MindMapError("该节点没有图")
            if target is not None:
                page = self.engine.create_graph_node_page(target[1], key, kind="graph")
                owner = parse_graph_page_id(page)
            else:
                self.engine.set_node_graph(owner, NodeGraph())
        self._enter_graph_page(owner)

    def _enter_graph_page(self, owner: str) -> None:
        """输入检查后切到图页，记录当前树页或父图的入口选择和视图。"""
        key = self._local_page_owner(owner)
        if key is not None:
            self.select_nodes([key])
        self._switch_page(graph_page_id(owner))

    def _graph_target(self) -> tuple[int, str]:
        """读取图的身份和最新已提交数据，防止模态对话框返回后覆盖另一个页面。"""
        owner = parse_graph_page_id(self.current_page_id)
        if self._disposed or owner is None or self.graph is None:
            raise MindMapError("当前页面没有图")
        return self.engine.document_generation, owner

    def _read_active_graph(self, target=None) -> NodeGraph:
        actual = self._graph_target()
        if target is not None and actual != target:
            raise MindMapError("图页已切换，请重新操作")
        graph = self.engine.node_graph(actual[1])
        if graph is None:
            raise MindMapError("图已删除")
        return graph

    def _write_active_graph(self, graph: NodeGraph, target=None) -> None:
        self._ensure_editable()
        actual = self._graph_target()
        if target is not None and actual != target:
            raise MindMapError("图页已切换，请重新操作")
        if self.engine.node_graph(actual[1]) is None:
            raise MindMapError("图已删除")
        self.engine.set_node_graph(actual[1], graph)

    @document_interaction
    def create_graph_group(self, node_ids: Iterable[str] | None = None) -> str:
        """将同层选择原地编组，然后编辑默认组名。取消命名保留已创建的组。"""
        self._ensure_editable()
        self._prepare_page_navigation()
        target = self._graph_target()
        graph = self._read_active_graph(target)
        keys = tuple(self.selected_node_ids() if node_ids is None else node_ids)
        if not _can_group_nodes(graph, keys):
            raise MindMapError("请选择至少两个同层图节点")
        key = next(available_graph_group_ids(node.id for node in graph.nodes))
        title = f"分组 {key[1:]}"
        updated = replace(graph, nodes=(*graph.nodes, GraphNode(key, title, text_format="markdown")),
                          groups=(*graph.groups, GraphGroup(key)))
        parent = graph.parent_groups().get(keys[0])
        updated = updated.with_group_parents({key: parent, **dict.fromkeys(keys, key)})
        self._commit_graph_group_edit(graph, updated, target)
        self.begin_edit(key)
        return key

    @document_interaction
    def ungroup_graph_node(self) -> None:
        """把成员提升到父层并还原连线，带待办、收藏或独立内容的标题保留为独立节点。"""
        self._ensure_editable()
        self._prepare_page_navigation()
        target = self._graph_target()
        graph = self._read_active_graph(target)
        key = self.current_node_id()
        group = next((entry for entry in graph.groups if entry.id == key), None)
        if group is None:
            raise MindMapError("请选择要解除的分组节点")
        updated = graph.with_group_parents(dict.fromkeys(group.member_ids, graph.parent_groups().get(key)))
        updated = replace(updated, groups=tuple(entry for entry in updated.groups if entry.id != key))
        node = self._document.nodes[key]
        keep_title = (node.task_checked is not None or node.favorite or node.attachment or node.hyperlink
                      or node.detail_page_id or node.submap_id
                      or node.extension_pages
                      or any(key in (edge.source, edge.target) for edge in updated.original_edges()))
        if not keep_title:
            updated = updated.with_content(tuple(node for node in updated.nodes if node.id != key), updated.edges)
        self._commit_graph_group_edit(graph, updated, target)
        self.select_nodes([key] if keep_title else group.member_ids)

    @document_interaction
    def add_graph_group_member(self, group_id: str, point: Point | None = None) -> str:
        """在指定组的内容区创建无连线的直属成员并原地编辑。"""
        self._ensure_editable()
        self._prepare_page_navigation()
        target = self._graph_target()
        graph = self._read_active_graph(target)
        frame = self.layout_result.group_frames.get(group_id)
        if frame is None:
            raise MindMapError("请选择有效的分组")
        body = frame.body
        x, y = point or body.center
        position = (max(body.x + 1, min(x, body.right - 1)), max(body.y + 1, min(y, body.bottom - 1)))
        key = _unused_node_ids(graph.nodes, 1)[0]
        updated = replace(graph, nodes=(*graph.nodes, GraphNode(key, "新节点", text_format="markdown")))
        updated = updated.with_group_parents({key: group_id})
        self._write_active_graph(self._keep_graph_placement(updated, {key: position}), target)
        self.begin_edit(key)
        return key

    @document_interaction
    def _set_graph_group_size(
        self, key: str, minimum: Point | None, *, target: tuple[int, str] | None = None,
        expected: NodeGraph | None = None,
    ) -> None:
        """一次保存组框最小宽高，传入 None 恢复完全自适应。

        鼠标操作传入按下时的 target 和 expected 防止覆盖其他视图的更新。最小宽高
        由引擎按场景逻辑像素校验，组或页面已变化时拒绝提交。
        """
        self._ensure_editable()
        target = self._graph_target() if target is None else target
        graph = self._read_active_graph(target)
        if expected is not None and graph != expected:
            raise MindMapError("图内容已在其他视图更新，请重新调整组框")
        if key not in {group.id for group in graph.groups}:
            raise MindMapError("请选择要调整的分组节点")
        groups = tuple(replace(group, min_size=minimum) if group.id == key else group for group in graph.groups)
        self._commit_graph_group_edit(graph, replace(graph, groups=groups), target)

    def _commit_graph_group_edit(self, original: NodeGraph, updated: NodeGraph, target: tuple[int, str]) -> None:
        """在 GUI 线程按原图身份提交一次组结构或尺寸编辑。"""
        self._ensure_editable()
        if self._read_active_graph(target) != original:
            raise MindMapError("图内容已在其他视图更新，请重新操作")
        if updated != original:
            self.view.cancel_interaction()
            self._write_active_graph(self._keep_graph_placement(updated), target)

    @document_interaction
    def auto_layout_graph_group(self, group_id: str) -> None:
        """只排列直属成员，以实际子组外框占位，保持外部坐标、视口及子组内的相对位置。"""
        if group_id is None:
            raise MindMapError("请选择有效的分组")
        self._auto_layout_graph_scope(group_id)

    @document_interaction
    def auto_layout_graph_top_level(self) -> None:
        """固定顶层包围框左上角，仅排列顶层对象，保留组内手工布局及当前视口。"""
        self._auto_layout_graph_scope(None)

    def _auto_layout_graph_scope(self, group_id: str | None) -> None:
        self._ensure_editable()
        if self.is_editing or not all(guard() for guard in tuple(self._navigation_guards)):
            raise MindMapError("请先完成编辑，再自动布局")
        target = self._graph_target()
        self.view.cancel_interaction()
        graph = self._read_active_graph(target)
        group = next((entry for entry in graph.groups if entry.id == group_id), None)
        if group_id is not None and group is None:
            raise MindMapError("请选择有效的分组")
        moved = layout_group_members(graph, self.layout_result, group, color=self._document.theme.accent)
        if moved:
            self._write_active_graph(self._keep_graph_placement(graph, moved), target)

    @document_interaction
    def auto_layout_graph(self) -> None:
        """让当前节点图恢复内置 DOT 分层布局，并将发起操作的视图调整为适应窗口。

        在画布的 GUI 线程调用。当前页须为非空、可编辑的图，且没有正在编辑的
        节点正文或面板输入法候选，否则抛出 MindMapError。取消拖动预览后读取
        正式图，一次事务清空手动坐标，保留节点、连线和分组。其他标签随事务同步，
        撤销可恢复全部原坐标。布局使用实测尺寸及完整连线，把同组节点排在一起。
        已处于自动布局时只适应窗口，不写入历史。调用返回 None。
        """
        self._ensure_editable()
        target = self._graph_target()
        if self.is_editing or not all(guard() for guard in tuple(self._navigation_guards)):
            raise MindMapError("请先完成编辑，再自动布局")
        self.view.cancel_interaction()
        graph = self._read_active_graph(target)
        if not graph.nodes:
            raise MindMapError("请先添加图节点")
        if graph.positions:
            self._write_active_graph(replace(graph, positions={}), target)
        self.fit_to_view()

    @document_interaction
    def _commit_graph_edge(
        self, replacement: GraphEdge, *, original: GraphEdge | None = None,
        target: tuple[int, str] | None = None, expected: NodeGraph | None = None,
    ) -> bool:
        """新增或改接一条有向边，original 为空表示新增。

        对话框用 target 核对图页身份；拖拽还传入按下时的 expected 快照，
        避免在释放后覆盖其他视图的修改。校验完成后保留边的声明顺序和手动坐标，
        通过一次引擎事务提交。无变化或拖拽快照失效返回 False，其他校验失败交给调用方提示。
        """
        self._ensure_editable()
        if self.is_composing or not all(guard() for guard in tuple(self._navigation_guards)):
            raise MindMapError("请先完成输入法候选，再编辑连线")
        current = self._read_active_graph(target)
        if expected is not None and current != expected:
            return False
        if original is not None and original not in current.edges:
            raise MindMapError("这条连线已删除，请重新操作")
        if replacement == original:
            return False
        ids = {node.id for node in current.nodes}
        if replacement.source not in ids or replacement.target not in ids:
            raise MindMapError("起点或终点已删除，请重新操作")
        if not graph_edge_in_scope(replacement, current.parent_groups()):
            raise MindMapError("连线的两端必须处于同一层")
        if replacement in current.edges:
            raise MindMapError("这条连线已存在")
        edges = list(current.edges)
        if original is None:
            edges.append(replacement)
        else:
            edges[edges.index(original)] = replacement
        self._write_active_graph(current.with_content(current.nodes, tuple(edges)), target)
        return True

    @document_interaction
    def add_graph_node(self, *, connect_from_selection=False) -> str:
        """新建图节点并进入原地编辑。Tab 在选中节点同层创建连接，Enter 在顶层新增。"""
        self._ensure_editable()
        self._prepare_page_navigation()
        graph = self._read_active_graph()
        key = _unused_node_ids(graph.nodes, 1)[0]
        nodes = (*graph.nodes, GraphNode(key, "新节点", text_format="markdown"))
        updated = graph.with_content(nodes, graph.edges)
        if connect_from_selection and self.selection_count == 1:
            source = self.current_node_id()
            updated = replace(updated, edges=(*updated.edges, GraphEdge(source, key)))
            updated = updated.with_group_parents({key: graph.parent_groups().get(source)})
        self._write_active_graph(updated)
        self.begin_edit(key)
        return key

    def _update_graph_node(self, node_id: str, **changes) -> None:
        """按当前图内局部标识更新正文、格式或宽度，整次修改只提交一次。

        changes 使用 GraphNode 的可编辑字段名。写入保留节点原标识、附页、连线和
        手动坐标。节点或图已失效时抛出 MindMapError。只在画布所属 GUI 线程调用。
        """
        graph = self._read_active_graph()
        if node_id not in self._document.nodes:
            raise MindMapError("要编辑的图节点已删除")
        nodes = tuple(replace(node, **changes) if node.id == node_id else node for node in graph.nodes)
        self._write_active_graph(replace(graph, nodes=nodes))

    @document_interaction
    def _delete_graph_selection(self, ids, edges=(), *, target=None, copied=False):
        """在同一次提交中删除所选节点、组后代、相连的边和独立选中的边。"""
        self._ensure_editable()
        selected = set(ids)
        selected_edges = frozenset(edges)
        if not (selected or selected_edges):
            return
        target = self._graph_target() if target is None else target
        if self.is_editing or not all(guard() for guard in tuple(self._navigation_guards)):
            raise MindMapError("请先完成编辑，再删除所选对象")
        graph = self._read_active_graph(target)
        if selected and not selected.issubset(node.id for node in graph.nodes):
            raise MindMapError("所选节点已变化，请重新选择")
        if not selected_edges.issubset(graph.edges):
            raise MindMapError("所选连线已变化，请重新选择")
        ids = graph.subtree_ids(selected)
        groups = [group for group in graph.groups if group.id in selected]
        count = len(graph.subtree_ids(key for group in groups for key in group.member_ids)) if groups else None
        nodes = tuple(node for node in graph.nodes if node.id not in ids)
        remaining = tuple(edge for edge in graph.edges if edge.source not in ids and edge.target not in ids
                          and edge not in selected_edges)
        extra = sum(edge.source not in ids and edge.target not in ids for edge in selected_edges)
        if ids and not copied:
            if not self._confirm_graph_node_removal(graph, ids, member_count=count, extra_edges=extra):
                return
        self._write_active_graph(graph.with_content(nodes, remaining), target)

    def _graph_owned_page_counts(self, graph: NodeGraph, ids) -> tuple[int, int, int]:
        """统计指定局部节点及其后代拥有的详情、子导图、图数量，用于删除确认。"""
        book = self._book_document
        detail = submap = child_graph = 0
        for entry in graph.nodes:
            if entry.id not in ids or entry.document_node_id is None:
                continue
            for key in book.owned_descendants(entry.document_node_id):
                node = book.nodes[key]
                detail += bool(node.detail_page_id)
                submap += bool(node.submap_id)
                child_graph += GRAPH_PAGE_TYPE in node.extension_pages
        return detail, submap, child_graph

    def _confirm_graph_node_removal(self, graph: NodeGraph, ids, *, member_count: int | None = None,
                                    extra_edges: int = 0) -> bool:
        """删除组后代或附页前确认范围，确认后核对图身份、权限及期间的内容变化。

        取消返回 False，普通节点无需弹窗。只读、切页或其他标签修改后不提交删除。
        """
        details, submaps, graphs = self._graph_owned_page_counts(graph, ids)
        if member_count is None and not (details or submaps or graphs):
            return True
        members = f"（其中 {member_count} 个组内成员）" if member_count is not None else ""
        extra = f"、另外选中的 {extra_edges} 条连线" if extra_edges else ""
        pages = "、".join(f"{count} 张{name}" for count, name in (
            (details, "详情页"), (submaps, "子导图"), (graphs, "图")) if count)
        page_suffix = f"，以及 {pages}" if pages else ""
        return self._confirm_page_deletion(
            "删除整组" if member_count is not None else "删除图节点及附属页面",
            f"将删除 {len(ids)} 个图节点{members}及其关联连线{extra}{page_suffix}。\n删除后可以撤销。",
        )

    def _copy_graph_nodes(self):
        """写入携带附页的专用图剪贴板，并提供现有图文本供其他程序使用。"""
        ids = self.selected_node_ids()
        if ids:
            fragment = self.engine.copy_graph_fragment(self._graph_target()[1], ids)
            record = fragment.root.extension_pages[GRAPH_PAGE_TYPE]
            graph = NodeGraph.from_data(record["data"], version=record["version"])
            mime = QMimeData()
            write_node_clipboard(mime, fragment, self.format_registry, json_mime=GRAPH_CLIPBOARD_MIME)
            mime.setText(format_graph_text(graph))
            QApplication.clipboard().setMimeData(mime)

    def _paste_graph_nodes(self) -> list[str]:
        """优先还原专用剪贴板的附页，纯文本继续按图文本规则粘贴。"""
        self._ensure_editable()
        mime = QApplication.clipboard().mimeData()
        if mime is None:
            return []
        target = self._graph_target()
        if (node_format := node_clipboard_format(mime, GRAPH_CLIPBOARD_MIME)) is not None:
            kind, codec = node_format
            document = decode_document(bytes(mime.data(kind)), format_id=codec,
                                       registry=self.format_registry if codec == "json" else None)
            record = document.root.extension_pages.get(GRAPH_PAGE_TYPE)
            if record is None or document.root.children or document.root.submap_id or document.root.detail_page_id:
                raise MindMapError("图剪贴板片段无效")
            source = NodeGraph.from_data(record["data"], version=record["version"])
            include_pages = self.engine.can_create_node_pages(self.current_page_id) or not any(
                node.document_node_id for node in source.nodes)
            if not include_pages:
                revision = self._branch_content_revision
                if QMessageBox.question(
                        self, "粘贴到详情页中的图", "是否只粘贴图节点、连线、分组和附件？附页仍保留在剪贴板。",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                    return []
                if revision != self._branch_content_revision:
                    raise MindMapError("确认期间图内容发生变化，请重新粘贴")
            self._prepare_page_navigation()
            self._ensure_editable()
            self._read_active_graph(target)
            keys = self.engine.paste_graph_fragment(target[1], document, include_pages=include_pages)
            if keys:
                self.reveal_nodes(keys)
            return keys
        fragment = parse_graph_text(mime.text())
        fragment = replace(fragment, nodes=tuple(replace(node, text_format="markdown") for node in fragment.nodes))
        if not fragment.nodes:
            return []
        self._prepare_page_navigation()
        graph = self._read_active_graph(target)
        keys = _unused_node_ids((*graph.nodes, *fragment.nodes), len(fragment.nodes))
        remap = {node.id: key for node, key in zip(fragment.nodes, keys, strict=True)}
        nodes = tuple(replace(node, id=remap[node.id]) for node in fragment.nodes)
        self._write_active_graph(graph.append_fragment(fragment, nodes, remap), target)
        self.reveal_nodes(keys)
        return keys

    @document_interaction
    def apply_graph_text(self, text: str) -> bool:
        """替换图的节点源码、连线和分组，保留同一局部 ID 的格式、宽度、收藏、附页与手动坐标。

        分组以输入声明为准。新的局部 ID 使用 Markdown 格式。输入解析后按当前图和权限校验，删除带附页
        节点时先确认范围。取消返回 False，成功或内容相同返回 True。只读、输入法
        候选或目标变化时抛出 MindMapError。
        """
        self._ensure_editable()
        parsed = parse_graph_text(text)
        self._prepare_page_navigation()
        target = self._graph_target()
        graph = self._read_active_graph(target)
        parsed_ids = {node.id for node in parsed.nodes}
        removed = {node.id for node in graph.nodes} - parsed_ids
        if not self._confirm_graph_node_removal(graph, removed):
            return False
        previous = {node.id: node for node in graph.nodes}
        nodes = tuple(replace(previous[node.id], title=node.title) if node.id in previous
                      else replace(node, text_format="markdown") for node in parsed.nodes)
        minima = {group.id: group.min_size for group in graph.groups}
        groups = tuple(replace(group, min_size=minima.get(group.id)) for group in parsed.groups)
        updated = replace(parsed, nodes=nodes, groups=groups,
                          positions={key: point for key, point in graph.positions.items() if key in parsed_ids})
        if (updated.groups != graph.groups and updated.nodes == graph.nodes and updated.edges == graph.edges):
            self.view.cancel_interaction()
            updated = self._keep_graph_placement(updated)
        self._write_active_graph(updated, target)
        return True

    def edit_graph_text(self) -> None:
        """打开本图的文本草稿。解析、权限或并发检查失败时在对话框内保留原文。"""
        self._prepare_page_navigation()
        target = self._graph_target()
        original = self._read_active_graph()
        dialog = QDialog(self)
        dialog.setWindowTitle("编辑图文本" if self.editable else "查看图文本")
        dialog.resize(640, 440)
        layout = QVBoxLayout(dialog)
        hint = QLabel('用 节点 app "应用" 声明节点，用 app -> core 连接两个已声明的节点。'
                      '用 节点 g1 "模块" 定义组节点，再用 分组 g1 app core 声明成员。'
                      '连线两端须同层，自动生成的「来源」行用于解组时还原连线。'
                      '保留节点标识可保留附页。', dialog)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        editor = _GraphTextEditor(dialog)
        editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        editor.setObjectName("graph_text_editor")
        editor.setAccessibleName("图文本")
        editor.setReadOnly(not self.editable)
        editor.setPlainText(format_graph_text(original))
        layout.addWidget(editor, 1)
        error = QLabel(dialog)
        error.setObjectName("graph_text_error")
        error.setTextFormat(Qt.TextFormat.PlainText)
        error.setStyleSheet(f"color:{self.ui_colors.error};")
        error.setWordWrap(True)
        error.hide()
        layout.addWidget(error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, parent=dialog)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消" if self.editable else "关闭")
        buttons.rejected.connect(dialog.reject)
        if self.editable:
            apply = buttons.addButton("应用", QDialogButtonBox.ButtonRole.AcceptRole)
            apply.setAutoDefault(False)

            def submit():
                try:
                    if editor.composing:
                        raise MindMapError("请先完成输入法候选")
                    graph = self._read_active_graph(target)
                    if replace(graph, positions=original.positions) != original:
                        raise MindMapError("图内容已在其他视图更新，请复制草稿后重新打开")
                    if not self.apply_graph_text(editor.source_text()):
                        return
                except (MindMapError, OSError) as exc:
                    error.setText(str(exc))
                    error.show()
                    editor.setFocus()
                    return
                dialog.accept()

            buttons.accepted.connect(submit)
        layout.addWidget(buttons)
        editor.setFocus()
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def choose_graph_edge(self) -> None:
        """从稳定节点标识选择起点和终点，确认时复查两端仍属于当前图。"""
        self._ensure_editable()
        self._prepare_page_navigation()
        target = self._graph_target()
        graph = self._read_active_graph()
        if not graph.nodes:
            raise MindMapError("请先添加图节点")
        dialog = QDialog(self)
        dialog.setWindowTitle("添加连线")
        layout = QFormLayout(dialog)
        source, destination = QComboBox(dialog), QComboBox(dialog)
        source.setAccessibleName("起点")
        destination.setAccessibleName("终点")
        labels = {}
        for node in graph.nodes:
            label = " ".join(node.title.splitlines()) or "（空标题）"
            labels[node.id] = f"{label}（{node.id}）"
            source.addItem(labels[node.id], node.id)
        selected = self.selected_node_ids()
        first = selected[0] if selected else graph.nodes[0].id
        second = selected[1] if len(selected) > 1 else None
        parents = graph.parent_groups()

        def sync_destination():
            start = source.currentData()
            wanted = destination.currentData() if destination.count() else second
            destination.clear()
            for key, label in labels.items():
                if parents.get(start) == parents.get(key):
                    destination.addItem(label, key)
            index = destination.findData(wanted)
            if index < 0:
                index = next((i for i in range(destination.count()) if destination.itemData(i) != start), 0)
            destination.setCurrentIndex(index)

        source.setCurrentIndex(source.findData(first))
        source.currentIndexChanged.connect(sync_destination)
        sync_destination()
        layout.addRow("起点", source)
        layout.addRow("终点", destination)
        error = QLabel(dialog)
        error.setTextFormat(Qt.TextFormat.PlainText)
        error.setStyleSheet(f"color:{self.ui_colors.error};")
        error.setWordWrap(True)
        error.hide()
        layout.addRow(error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
                                   parent=dialog)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("添加")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")

        def submit():
            try:
                edge = GraphEdge(source.currentData(), destination.currentData())
                self._commit_graph_edge(edge, target=target)
            except MindMapError as exc:
                error.setText(str(exc))
                error.show()
                return
            dialog.accept()

        buttons.accepted.connect(submit)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def graph_edge_at(self, position: QPoint) -> GraphEdge | None:
        """按视口逻辑像素查询点中的连线，空白、树页或正在编辑时返回 None。

        优先匹配实际的线身描边和箭头。线身附近保留固定屏幕容差，只有没有直接
        命中时才使用容差结果。同级命中按图中连线的绘制顺序取最上层。
        仅在所属 GUI 线程查询，不改写选线、视口或引擎状态。
        """
        if self.graph is None or self.is_editing:
            return None
        point = self.view.mapToScene(position)
        tolerance = 5 / self.zoom_factor
        stroker = QPainterPathStroker()
        stroker.setWidth(2 * tolerance)
        nearby = None
        for edge in reversed(self._graph_stacking.edge_order):
            item = self.branch_items.get(edge.key)
            if item is None:
                continue
            hit_bounds = item.sceneBoundingRect().adjusted(-tolerance, -tolerance, tolerance, tolerance)
            if not hit_bounds.contains(point) or not self.view.graph_point_visible(item.zValue(), position):
                continue
            local = item.mapFromScene(point)
            if item.shape().contains(local):
                return edge
            if nearby is None and stroker.createStroke(item.path()).contains(local):
                nearby = edge
        return nearby

    def _graph_objects_in_rect(self, rect: QRect, *, edges_only=False) -> tuple[set[str], set[GraphEdge]]:
        """按可见卡片、线身和箭头与选框的交集命中。每个组的完整外框须在选框内。"""
        nodes, edges = set(), set()
        if self.graph is None or rect.isEmpty():
            return nodes, edges
        area = QRectF(rect)
        transform = self.view.viewportTransform()
        items = self.view.items(rect, Qt.ItemSelectionMode.IntersectsItemBoundingRect)
        occluders = self.view.graph_occluders(items)
        for item in items:
            if isinstance(item, BranchItem):
                hits, key = edges, item.data(Qt.ItemDataRole.UserRole)
            elif not edges_only and isinstance(item, (NodeItem, GraphGroupItem)):
                hits = nodes
                key = item.node.id if isinstance(item, NodeItem) else item.data(Qt.ItemDataRole.UserRole)
                if (frame := self.layout_result.group_frames.get(key)) is not None:
                    box = frame.bounds
                    group_rect = transform.mapRect(QRectF(box.x, box.y, box.width, box.height))
                    if key in nodes or not area.contains(group_rect):
                        continue
            else:
                continue
            outline = item.deviceTransform(transform).map(item.shape())
            bounds = area.intersected(outline.boundingRect())
            if not bounds.isEmpty() and outline.intersects(
                    self.view.graph_visible_region(item.zValue(), bounds, occluders=occluders)):
                hits.add(key)
        return nodes, edges

    def _graph_delete_menu_action(self, menu):
        """冻结右键时的选区及图页身份，避免菜单打开期间误删其他对象。"""
        nodes, edges = tuple(self.selected_node_ids()), self._selected_edges
        target = self._graph_target()
        if nodes:
            label = "删除所选" if edges or len(nodes) > 1 else "删除"
        else:
            label = "删除连线" if len(edges) == 1 else f"删除所选 {len(edges)} 条连线"
        action = QAction(label, menu)
        action.setEnabled(self._actions["delete"].isEnabled())
        action.triggered.connect(
            lambda: self.call(lambda: self._delete_graph_selection(nodes, edges, target=target)))
        return action

    def _show_graph_edge_menu(self, global_position: QPoint) -> None:
        """在所选连线上打开操作菜单，混合选择共用节点菜单的删除动作。"""
        if not self._selected_edges:
            return
        menu = QMenu(self)
        menu.addAction(self._graph_delete_menu_action(menu))
        self._add_task_menu_actions(menu)
        try:
            menu.exec(global_position)
        finally:
            menu.deleteLater()

    def graph_edge_context_menu(self, position: QPoint, global_position: QPoint) -> bool:
        """在 GUI 线程处理视口位置的连线右键操作，菜单使用全局屏幕位置。

        命中已选连线时保留整组，命中未选连线时单选该条。显示菜单后返回 True；
        未命中时返回 False，供调用方打开画布菜单。菜单关闭后按打开时的图页和选线校验删除。
        """
        edge = self.graph_edge_at(position)
        if edge is None:
            return False
        controller = self.view.graph_edge_edit
        if edge not in controller.selected_edges:
            controller.select_edge(edge)
        self._show_graph_edge_menu(global_position)
        return True

    def confirm_remove_graph(self) -> None:
        """确认删除当前图，重新校验页面与数据，避免确认期间删除其他标签更新后的内容。"""
        self._ensure_editable()
        self._prepare_page_navigation()
        target = self._graph_target()
        graph = self._read_active_graph(target)
        details, submaps, graphs = self._graph_owned_page_counts(graph, {node.id for node in graph.nodes})
        if self._confirm_page_deletion(
            "删除此图",
            f"将删除此图的 {len(graph.nodes)} 个节点及其连线，以及 {details} 张详情页、"
            f"{submaps} 张子导图、{graphs} 张下级图。\n删除后可以撤销。",
        ):
            self.engine.remove_node_graph(target[1])
