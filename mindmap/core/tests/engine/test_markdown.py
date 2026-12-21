"""验证节点文档、图片引用和按需格式升级的一致性。"""

import pytest
from mindmap_core import Asset, GraphNode, MindMapEngine, MindMapError, NodeGraph
from mindmap_core.formats import from_dict, load_directory, prepare_directory_update, save_directory, to_dict
from mindmap_core.markdown import empty_markdown


def illustrated(image):
    return {"source": f"# 中文\n\n![示例](mindmap-asset:{image.id})", "images": [image.id]}


def test_markdown_shared_image_and_incremental_version(tmp_path):
    path = tmp_path / "配图"
    engine = MindMapEngine()
    node = engine.add_child(engine.root_id, "文字配图")
    image = Asset.from_bytes(b"png")
    engine.attach_image(node, image.data)
    engine.set_markdown_document(node, empty_markdown())
    first = engine.capture_save_snapshot()
    version = save_directory(first.document, path)
    engine.set_markdown_document(node, illustrated(image))
    second = engine.capture_save_snapshot()
    update = prepare_directory_update(second, first, version)
    assert update.manifest["schema_version"] == 2 and not update.assets
    version = save_directory(update, path)
    assert load_directory(path) == second.document
    assert engine.markdown_image(node, image.id) == image
    with pytest.raises(MindMapError):
        engine.markdown_image(engine.root_id, image.id)
    engine.remove_extension_page(node, "markdown")
    update = prepare_directory_update(engine.capture_save_snapshot(), second, version)
    assert update.manifest["schema_version"] == 1 and not update.removed
    save_directory(update, path)
    assert load_directory(path) == engine.document
    assert image.id in engine.document.assets


def test_markdown_document_copy_paste_and_undo():
    engine = MindMapEngine()
    node = engine.add_child(engine.root_id, "文档")
    image = Asset.from_bytes(b"png")
    engine.set_markdown_document(node, illustrated(image), [image])
    fragment = engine.copy_fragment([node])
    target = MindMapEngine()
    other, = target.paste_fragment(target.root_id, fragment)
    assert target.markdown_image(other, image.id) == image
    target.remove_extension_page(other, "markdown")
    assert not target.document.assets
    target.undo()
    assert target.extension_page(other, "markdown")["data"] == illustrated(image)
    target.redo()
    assert not target.document.assets
    assert engine.markdown_image(node, image.id) == image


def test_tree_detail_accepts_document_but_graph_member_rejects_it():
    engine = MindMapEngine()
    owner = engine.root_id
    engine.set_node_graph(owner, NodeGraph((GraphNode("n", "图节点"),)))
    detail = engine.create_graph_node_page(owner, "n", kind="detail")
    member = engine.graph_node_document_id(owner, "n")
    with pytest.raises(MindMapError, match="仅树形"):
        engine.set_markdown_document(member, empty_markdown())
    detail_root = engine.page_document(detail).root_id
    engine.set_markdown_document(detail_root, empty_markdown())
    assert engine.extension_page(detail_root, "markdown")["data"] == empty_markdown()
    assert engine.extension_page(member, "markdown") is None


def test_only_markdown_images_require_a_new_archive_version():
    engine = MindMapEngine()
    node = engine.root_id
    engine.set_markdown_document(node, {"source": "# 纯文字", "images": []})
    assert to_dict(engine.document)["schema_version"] == 7
    image = Asset.from_bytes(b"png")
    engine.set_markdown_document(node, illustrated(image), [image])
    encoded = to_dict(engine.document)
    assert encoded["schema_version"] == 19 and from_dict(encoded) == engine.document
    encoded["schema_version"] = 18
    with pytest.raises(MindMapError, match="19"):
        from_dict(encoded)


def test_markdown_invalid_data_and_image_owner_rollback():
    engine = MindMapEngine()
    node = engine.add_image_child(engine.root_id, b"image", width=64)
    before = engine.document
    with pytest.raises(MindMapError):
        engine.set_markdown_document(node, empty_markdown())
    image = Asset.from_bytes(b"other")
    for data, new in [(illustrated(image), []), ({"source": "", "images": [image.id]}, [image]),
                      (empty_markdown(), [image]), ({"source": 123, "images": []}, [])]:
        with pytest.raises(MindMapError):
            engine.set_markdown_document(engine.root_id, data, new)
        assert engine.document == before
