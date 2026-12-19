"""任务节点的选区语义、连续树分支、结构变化及图内标识。"""

import pytest
from mindmap_core import (
    GraphEdge,
    GraphGroup,
    GraphNode,
    MindMapDocument,
    MindMapEngine,
    MindMapError,
    Node,
    NodeGraph,
)
from mindmap_core.node_pages import graph_page_id


def _states(engine, *keys):
    return [engine.get_node(key).task_checked for key in keys]


def test_deep_tasks_do_not_recurse_and_one_undo_restores_the_whole_chain():
    document = MindMapDocument.new("超长任务链")
    parent = document.root
    for index in range(1200):
        child = Node(str(index))
        parent.children.append(child.id)
        document.nodes[child.id] = child
        parent = child
    engine = MindMapEngine(document)
    engine.set_node_tasks(list(document.nodes), "add")
    engine.set_node_tasks([document.root_id], "check")
    assert all(node.task_checked for node in engine.document.nodes.values())
    engine.set_node_tasks([parent.id], "uncheck")
    assert all(node.task_checked is False for node in engine.document.nodes.values())
    assert engine.undo() and all(node.task_checked for node in engine.document.nodes.values())


def test_bidirectional_tasks_ignore_folding_and_stop_at_normal_nodes():
    engine = MindMapEngine()
    root = engine.root_id
    parent = engine.add_child(root, "功能验收")
    first = engine.add_child(parent, "检查节点链接")
    second = engine.add_child(parent, "验证 PDF 导出")
    plain = engine.add_child(root, "前端开发")
    isolated = engine.add_child(plain, "登录页面")
    child = engine.add_child(isolated, "按钮")
    keys = [root, parent, first, second, plain, isolated, child]
    engine.set_node_tasks([root, parent, first, second, isolated, child], "add")
    engine.set_expanded(parent, False)
    engine.mark_saved()
    events = []
    engine.subscribe(events.append)
    engine.set_node_tasks([parent, root, plain, first, parent], "check")
    assert _states(engine, *keys) == [True, True, True, True, None, False, False]
    assert not engine.get_node(parent).expanded and len(events) == 1
    assert engine.undo() and not engine.is_dirty
    assert _states(engine, *keys) == [False, False, False, False, None, False, False]
    assert engine.redo()
    engine.set_node_tasks([second], "uncheck")
    assert _states(engine, *keys) == [False, False, True, False, None, False, False]
    engine.set_node_tasks([parent], "uncheck")
    assert _states(engine, first, second) == [False, False]
    engine.set_node_tasks([child, plain], "check")
    assert _states(engine, root, plain, isolated, child) == [False, None, True, True]
    engine.set_node_tasks([first, second], "check")
    assert _states(engine, root, parent) == [True, True]
    revision = engine.revision
    engine.set_node_tasks([parent, plain], "check")
    engine.set_node_tasks([root, first, child], "add")
    assert engine.revision == revision


def test_add_remove_reconnects_branches_without_overwriting_existing_contents():
    engine = MindMapEngine()
    root = engine.root_id
    middle = engine.add_child(root, "接口文档")
    leaf = engine.add_child(middle, "已核对")
    engine.set_node_attachment(middle, ("说明.txt", b"attached"))
    engine.update_node(middle, hyperlink="https://example.org", tags=["验收"])
    before = engine.get_node(middle)
    engine.set_node_tasks([leaf], "add")
    engine.set_node_tasks([leaf], "check")
    engine.set_node_tasks([root, middle, leaf], "add")
    assert _states(engine, root, middle, leaf) == [True, True, True]
    another = engine.add_child(middle, "待审核")
    engine.set_node_tasks([middle, another], "add")
    assert _states(engine, root, middle, leaf, another) == [False, False, True, False]
    engine.set_node_tasks([another], "remove")
    assert _states(engine, root, middle, another) == [True, True, None]
    engine.remove_nodes([another])
    engine.set_node_tasks([middle], "remove")
    assert engine.get_node(middle) == before
    engine.set_node_tasks([leaf], "uncheck")
    assert _states(engine, root, middle, leaf) == [True, None, False]
    engine.set_node_tasks([middle], "add")
    assert _states(engine, root, middle, leaf) == [False, False, False]


def test_reparent_delete_and_paste_recompute_both_branches_in_same_undo():
    engine = MindMapEngine()
    left = engine.add_child(engine.root_id, "原分支")
    right = engine.add_child(engine.root_id, "新分支")
    done = engine.add_child(left, "已完成")
    pending = engine.add_child(left, "未完成")
    other = engine.add_child(right, "已核对")
    engine.set_node_tasks([left, right, done, pending, other], "add")
    engine.set_node_tasks([done, other], "check")
    assert _states(engine, left, right) == [False, True]
    original = engine.document
    engine.move_nodes([pending], right)
    assert _states(engine, left, right, pending, other) == [True, False, False, True]
    assert engine.undo() and engine.document == original and engine.redo()
    [copy] = engine.copy_nodes([pending], left)
    assert _states(engine, left, copy) == [False, False]
    engine.remove_nodes([pending, done])
    assert _states(engine, left, right) == [False, True]
    engine.remove_nodes([copy, other])
    assert _states(engine, left, right) == [False, True]
    engine.set_node_tasks([right], "uncheck")
    assert _states(engine, right) == [False]


def test_tasks_on_submap_detail_reference_and_inspiration_stay_on_their_own_page():
    engine = MindMapEngine()
    owner = engine.add_child(engine.root_id, "入口")
    reference = engine.add_child(engine.root_id, "引用")
    pages = [engine.create_submap(owner), engine.create_detail_page(owner)]
    subroot, detail = [engine.page_document(page).root_id for page in pages]
    engine.set_page_reference(reference, subroot)
    idea = engine.add_inspiration("灵感", position=(1, 1))
    other = engine.add_inspiration("另一项", position=(40, 1))
    engine.set_node_tasks([owner, reference], "add")
    for keys in ([subroot], [detail], [idea, other]):
        engine.set_node_tasks(keys, "add")
    engine.set_node_tasks([subroot], "check")
    assert _states(engine, owner, reference, subroot, detail, idea) == [False, False, True, False, False]
    engine.set_node_tasks([owner, reference], "check")
    assert _states(engine, detail, idea, other) == [False, False, False]
    engine.set_node_tasks([idea, other], "check")
    assert _states(engine, idea, other) == [True, True]
    engine.set_page_reference(reference, None)
    engine.convert_submap_to_descendants(owner)
    assert engine.get_node(owner).children == [subroot] and engine.get_node(subroot).task_checked


def test_graph_tasks_are_local_to_graph_and_independent_of_edges_groups_and_pages():
    engine = MindMapEngine()
    owner = engine.root_id
    other = engine.add_child(owner, "另一张图")
    graph = NodeGraph(tuple(GraphNode(key, key) for key in ("g", "sub", "a", "b", "ordinary")),
                      (GraphEdge("g", "b"),), groups=(GraphGroup("g", ("sub",)), GraphGroup("sub", ("a",))))
    for key in (owner, other):
        engine.set_node_graph(key, graph)
    submap = engine.create_graph_node_page(owner, "g", kind="submap")
    page = graph_page_id(owner)
    changes = []
    engine.subscribe(changes.append)
    engine.set_node_tasks(["g", "sub", "a", "b"], "add", graph_owner_id=owner)
    baseline = engine.document
    engine.set_node_tasks(["g", "ordinary", "g"], "check", graph_owner_id=owner)
    assert changes[-1].changes.page_id == page
    assert [node.task_checked for node in engine.node_graph(owner).nodes] == [True, False, False, False, None]
    assert engine.page_document(page).nodes["g"].task_checked
    assert engine.page_document(submap).root.task_checked is None and engine.node_graph(other) == graph
    assert engine.undo() and engine.document == baseline and engine.redo()
    revision = engine.revision
    engine.set_node_tasks(["g", "ordinary"], "check", graph_owner_id=owner)
    assert engine.revision == revision
    engine.set_node_tasks(["sub", "b", "ordinary"], "check", graph_owner_id=owner)
    engine.set_node_tasks(["g"], "remove", graph_owner_id=owner)
    assert [node.task_checked for node in engine.node_graph(owner).nodes] == [None, True, False, True, None]
    entity = engine.graph_node_document_id(owner, "g")
    with pytest.raises(MindMapError, match="局部标识"):
        engine.set_node_tasks([entity], "add")


def test_invalid_or_stale_targets_cannot_partially_change_the_document():
    engine = MindMapEngine()
    root = engine.root_id
    page = engine.create_detail_page(root)
    detail = engine.page_document(page).root_id
    engine.set_node_graph(root, NodeGraph((GraphNode("n", "项目"),)))
    baseline = engine.document, engine.revision
    for keys, command, owner in (
        ([], "add", None), (root, "check", None), ([root], "toggle", None),
        ([root, "missing"], "add", None), ([root, detail], "check", None),
        (["n", "missing"], "add", root), (["n"], "add", "missing"),
    ):
        with pytest.raises(MindMapError):
            engine.set_node_tasks(keys, command, graph_owner_id=owner)
        assert (engine.document, engine.revision) == baseline
    with pytest.raises(MindMapError):
        engine.update_node(root, task_checked=True)
    assert (engine.document, engine.revision) == baseline
