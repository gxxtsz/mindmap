"""原生文件、目录和 JSON 中的任务状态及最低可读版本。"""

import pytest
from mindmap_core import GraphNode, MindMapEngine, MindMapError, NodeGraph
from mindmap_core.formats import (
    from_dict,
    load_directory,
    load_document,
    save_directory,
    save_document,
    to_dict,
)
from mindmap_core.node_pages import GRAPH_PAGE_TYPE


@pytest.mark.parametrize("tree,graph", [(True, False), (False, True), (True, True)])
def test_task_roundtrip_and_removal_restore_compatible_versions(tmp_path, tree, graph):
    engine = MindMapEngine()
    root = engine.root_id
    first = engine.add_child(root, "任务一")
    second = engine.add_child(root, "任务二")
    engine.set_node_graph(root, NodeGraph((GraphNode("a", "节点甲"), GraphNode("b", "节点乙"))))
    original = to_dict(engine.document)
    assert original["schema_version"] == 7
    assert all("task_checked" not in node for node in original["nodes"])
    old = MindMapEngine(from_dict(original))
    assert old.get_node(first).task_checked is None and old.node_graph(root).nodes[0].task_checked is None
    if tree:
        engine.set_node_tasks([first, second], "add")
        engine.set_node_tasks([second], "check")
    if graph:
        engine.set_node_tasks(["a", "b"], "add", graph_owner_id=root)
        engine.set_node_tasks(["b"], "check", graph_owner_id=root)
    document = engine.document
    encoded = to_dict(document)
    assert encoded["schema_version"] == 18
    nodes = {node["id"]: node for node in encoded["nodes"]}
    assert nodes[first].get("task_checked") is (False if tree else None)
    assert nodes[second].get("task_checked") is (True if tree else None)
    record = nodes[root]["extension_pages"][GRAPH_PAGE_TYPE]
    assert record["version"] == (12 if graph else 1)
    assert record["data"]["nodes"][0].get("task_checked") is (False if graph else None)
    assert record["data"]["nodes"][1].get("task_checked") is (True if graph else None)
    path, folder = tmp_path / "任务.mindmap", tmp_path / "清单"
    save_document(document, path)
    save_directory(document, folder)
    assert from_dict(encoded) == load_document(path) == load_directory(folder) == document
    encoded["schema_version"] = 17
    with pytest.raises(MindMapError, match="版本 18"):
        from_dict(encoded)
    engine.set_node_tasks([first, second], "remove")
    engine.set_node_tasks(["a", "b"], "remove", graph_owner_id=root)
    assert to_dict(engine.document) == original


@pytest.mark.parametrize("invalid", [None, 0, 1, "false", []])
def test_serialized_tasks_must_be_booleans_when_present(invalid):
    engine = MindMapEngine()
    engine.set_node_tasks([engine.root_id], "add")
    data = to_dict(engine.document)
    data["nodes"][0]["task_checked"] = invalid
    with pytest.raises(MindMapError, match="布尔值"):
        from_dict(data)
    graph = NodeGraph((GraphNode("x", "节点", task_checked=True),)).to_data()
    graph["nodes"][0]["task_checked"] = invalid
    with pytest.raises(MindMapError, match="布尔值"):
        NodeGraph.from_data(graph)
