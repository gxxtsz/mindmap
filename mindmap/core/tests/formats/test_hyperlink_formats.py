"""节点链接的原生保存、旧版本兼容及复制回归。"""

from dataclasses import replace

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
from mindmap_core.node_pages import GRAPH_PAGE_TYPE, graph_page_id


def test_tree_and_graph_hyperlinks_roundtrip_with_minimum_versions(tmp_path):
    engine = MindMapEngine()
    tree_address = "mailto:reader@example.com"
    graph_address = "https://example.com/docs?q=hello#details"
    owner = engine.add_child(engine.root_id, "图入口")
    engine.update_node(owner, hyperlink=tree_address)
    tree_data = to_dict(engine.document)
    assert tree_data["schema_version"] == 5
    assert from_dict(tree_data).nodes[owner].hyperlink == tree_address

    graph = NodeGraph((GraphNode("a", "甲", favorite=True), GraphNode("b", "乙")))
    engine.set_node_graph(owner, graph)
    old_data = to_dict(engine.document)
    assert old_data["schema_version"] == 16
    old_graph = from_dict(old_data).page_view(graph_page_id(owner)).nodes["a"]
    assert old_graph.favorite and old_graph.hyperlink == ""

    linked = replace(graph.nodes[0], hyperlink=graph_address)
    engine.set_node_graph(owner, replace(graph, nodes=(linked, graph.nodes[1])))
    document = engine.document
    encoded = to_dict(document)
    assert encoded["schema_version"] == 17
    owner_record = next(record for record in encoded["nodes"] if record["id"] == owner)
    graph_record = owner_record["extension_pages"][GRAPH_PAGE_TYPE]
    assert graph_record["version"] == 11
    assert graph_record["data"]["nodes"][0]["hyperlink"] == graph_address
    assert "hyperlink" not in graph_record["data"]["nodes"][1]

    native = tmp_path / "链接.mindmap"
    json_path = tmp_path / "链接.json"
    directory = tmp_path / "导图目录"
    save_document(document, native)
    save_document(document, json_path)
    save_directory(document, directory)
    for loaded in (load_document(native), load_document(json_path), load_directory(directory)):
        assert loaded == document
        assert loaded.nodes[owner].hyperlink == tree_address
        assert loaded.page_view(graph_page_id(owner)).nodes["a"].hyperlink == graph_address

    encoded["schema_version"] = 16
    with pytest.raises(MindMapError, match="图节点链接需要文档版本 17"):
        from_dict(encoded)

    encoded["schema_version"] = 17
    graph_record["data"]["nodes"][0]["hyperlink"] = {"address": graph_address}
    with pytest.raises(MindMapError, match="图节点链接必须为字符串"):
        from_dict(encoded)


def test_graph_hyperlink_survives_undo_and_copy_with_bound_page():
    engine = MindMapEngine()
    owner = engine.add_child(engine.root_id, "图入口")
    engine.set_node_graph(owner, NodeGraph((GraphNode("a", "带详情页的图节点"),)))
    detail = engine.create_graph_node_page(owner, "a", kind="detail")
    page = graph_page_id(owner)
    graph = engine.node_graph(owner)
    address = "https://example.com/details"
    linked = replace(graph.nodes[0], hyperlink=address)
    engine.set_node_graph(owner, replace(graph, nodes=(linked,)))

    assert engine.page_document(page).nodes["a"].hyperlink == address
    assert engine.page_document(detail).root.hyperlink == ""
    assert engine.undo() and engine.page_document(page).nodes["a"].hyperlink == ""
    assert engine.redo() and engine.page_document(page).nodes["a"].hyperlink == address

    [copy] = engine.copy_nodes([owner], engine.root_id)
    assert engine.node_graph(copy).nodes[0].hyperlink == address
    [pasted] = engine.paste_graph_fragment(owner, engine.copy_graph_fragment(owner, ["a"]))
    assert engine.page_document(page).nodes[pasted].hyperlink == address
