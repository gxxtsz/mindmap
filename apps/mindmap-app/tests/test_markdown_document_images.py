"""用真实 WebEngine 和离屏剪贴板验证 Markdown 文档间的图文复制。"""

import json

import pytest
from mindmap_core import Asset, MindMapError
from mindmap_core.formats import load_directory
from PySide6.QtCore import QBuffer, QIODevice, QMimeData, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from .markdown_helpers import insert, opened, script
from .markdown_helpers import window as window


@pytest.fixture
def clipboard(qapp):
    if qapp.platformName() != "offscreen":
        pytest.skip("跨文档复制测试只允许在离屏平台使用独立剪贴板")
    return QApplication.clipboard()


def _image():
    png = QImage(56, 37, QImage.Format.Format_RGB32)
    png.fill(Qt.GlobalColor.red)
    buffer = QBuffer()
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly) and png.save(buffer, "PNG")
    return Asset.from_bytes(bytes(buffer.data()))


def _shortcut(qtbot, page, key):
    qtbot.keyClick(page.web.focusProxy(), key, Qt.KeyboardModifier.ControlModifier)


def _visible(qtbot, page):
    return script(qtbot, page, "document.querySelector('.ProseMirror img')?.naturalWidth === 56")


def test_invalid_image_clears_progress_and_keeps_draft(window, qtbot):
    """剪贴板里有损坏的图片时，应结束加载并保留可保存的正文。"""
    view = window.documents.active
    view.pages.open_page(view.engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    insert(qtbot, page, "保留原文")
    script(qtbot, page, """
        const data = new DataTransfer()
        data.items.add(new File(['broken'], '截图.png', {type:'image/png'}))
        document.querySelector('.ProseMirror').dispatchEvent(new ClipboardEvent('paste', {
            bubbles:true, cancelable:true, clipboardData:data
        }))
    """)
    qtbot.waitUntil(lambda: "插入图片失败" in window.operation_log.plain_text(), timeout=3000)
    qtbot.waitUntil(lambda: script(qtbot, page, "!document.querySelector('.image-upload')"), timeout=3000)
    assert view.document.save()
    saved = load_directory(view.document.path)
    assert not saved.assets and saved.root.extension_pages["markdown"]["data"]["source"].strip() == "保留原文"
    view.pages.close_page()
    assert not view.pages.active


@pytest.mark.parametrize("key", [Qt.Key.Key_C, Qt.Key.Key_X])
def test_copy_image_between_markdown_pages(clipboard, window, qtbot, key):
    """剪切时原页保存会释放资源，目标仍能粘贴、撤销、重做，保存后可再次打开。"""
    view = window.documents.active
    engine, pages = view.engine, view.pages
    src = engine.root_id
    dst = engine.add_child(src, "收集资料")
    image = _image()
    data = {"source": f"操作步骤\n\n![示例](mindmap-asset:{image.id})\n", "images": [image.id]}
    engine.set_markdown_document(src, data, [image])
    pages.open_markdown(src)
    source = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: _visible(qtbot, source))
    script(qtbot, source, "document.querySelector('.ProseMirror').focus()")
    _shortcut(qtbot, source, Qt.Key.Key_A)
    _shortcut(qtbot, source, key)
    qtbot.waitUntil(lambda: image.id in clipboard.text())
    pages.close_page()
    assert not pages.active
    if key == Qt.Key.Key_X:
        assert not engine.document.assets
    assert view.document.save()
    pages.open_page(dst, "markdown", create=True)
    target = opened(qtbot, window, view)
    script(qtbot, target, "document.querySelector('.ProseMirror').focus()")
    _shortcut(qtbot, target, Qt.Key.Key_V)
    qtbot.waitUntil(lambda: _visible(qtbot, target), timeout=3000)
    assert view.document.save()
    assert engine.markdown_image(dst, image.id) == image
    _shortcut(qtbot, target, Qt.Key.Key_Z)
    qtbot.waitUntil(lambda: not _visible(qtbot, target))
    assert view.document.save()
    assert not engine.extension_page(dst, "markdown")["data"]["images"]
    _shortcut(qtbot, target, Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: _visible(qtbot, target))
    assert view.document.save()
    saved = load_directory(view.document.path)
    result = saved.nodes[dst].extension_pages["markdown"]["data"]
    assert result["images"] == [image.id] and "操作步骤" in result["source"]
    assert "data:image" not in result["source"] and saved.assets == {image.id: image}
    pages.close_page()
    assert not pages.active
    pages.open_markdown(dst)
    restored = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: _visible(qtbot, restored))


def test_markdown_copy_screenshot_across_tabs(clipboard, window, qtbot):
    """从剪贴板插入截图后跨标签粘贴，撤销一次只移除刚刚粘贴的图文。"""
    view = window.documents.active
    engine = view.engine
    dst = engine.add_child(engine.root_id, "摘录")
    view.pages.open_page(engine.root_id, "markdown", create=True)
    source = opened(qtbot, window, view)
    insert(qtbot, source, "预览截图")
    qtbot.keyClick(source.web.focusProxy(), Qt.Key.Key_Return)
    clipboard.setImage(QImage.fromData(_image().data))
    _shortcut(qtbot, source, Qt.Key.Key_V)
    qtbot.waitUntil(lambda: _visible(qtbot, source))
    _shortcut(qtbot, source, Qt.Key.Key_A)
    _shortcut(qtbot, source, Qt.Key.Key_C)
    qtbot.waitUntil(lambda: "mindmap-asset:" in clipboard.text())
    assert view.duplicate()
    second = window.documents.active
    opened(qtbot, window, second)
    second.pages.open_page(dst, "markdown", create=True)
    target = opened(qtbot, window, second)
    insert(qtbot, target, "保留前文")
    _shortcut(qtbot, target, Qt.Key.Key_V)
    qtbot.waitUntil(lambda: _visible(qtbot, target))
    _shortcut(qtbot, target, Qt.Key.Key_Z)
    qtbot.waitUntil(lambda: not _visible(qtbot, target))
    assert second.document.save()
    assert engine.extension_page(dst, "markdown")["data"]["source"].strip() == "保留前文"


@pytest.mark.parametrize("replace", [False, True])
def test_keep_typing_during_markdown_image_paste(clipboard, window, qtbot, replace):
    """不等宿主返回图片校验结果就续写，保留新输入，选区冲突时提示用户重试。"""
    view = window.documents.active
    engine, pages = view.engine, view.pages
    dst = engine.add_child(engine.root_id, "摘录")
    image = _image()
    data = {"source": f"插图\n\n![示例](mindmap-asset:{image.id})\n", "images": [image.id]}
    engine.set_markdown_document(engine.root_id, data, [image])
    pages.open_markdown(engine.root_id)
    source = opened(qtbot, window, view)
    qtbot.waitUntil(lambda: _visible(qtbot, source))
    _shortcut(qtbot, source, Qt.Key.Key_A)
    _shortcut(qtbot, source, Qt.Key.Key_C)
    qtbot.waitUntil(lambda: image.id in clipboard.text())
    pages.open_page(dst, "markdown", create=True)
    target = opened(qtbot, window, view)
    insert(qtbot, target, "原文")
    if replace:
        # 在同一个浏览器事件循环里替换原选区，确保校验回调不会先到达。
        script(qtbot, target, """
            const dom = document.querySelector('.ProseMirror')
            document.execCommand('selectAll')
            const data = new DataTransfer()
            data.setData('text/html', %s)
            dom.dispatchEvent(new ClipboardEvent('paste', {clipboardData:data, bubbles:true, cancelable:true}))
            document.execCommand('insertText', false, '改写')
        """ % json.dumps(clipboard.mimeData().html()))
        qtbot.waitUntil(lambda: "再次粘贴" in window.operation_log.plain_text(), timeout=3000)
        assert view.document.save()
        result = load_directory(view.document.path).nodes[dst].extension_pages["markdown"]["data"]
        assert not result["images"] and result["source"].strip() == "改写"
        return

    _shortcut(qtbot, target, Qt.Key.Key_V)
    qtbot.keyClick(target.web.focusProxy(), Qt.Key.Key_X)
    qtbot.waitUntil(lambda: _visible(qtbot, target), timeout=3000)
    assert view.document.save()
    pasted = engine.extension_page(dst, "markdown")["data"]["source"].strip()
    assert pasted.endswith(f"(mindmap-asset:{image.id})\n\nx")
    _shortcut(qtbot, target, Qt.Key.Key_Z)
    assert view.document.save()
    after_undo = engine.extension_page(dst, "markdown")["data"]
    assert after_undo["images"] == [image.id] and after_undo["source"].strip() == pasted.removesuffix("\n\nx")
    _shortcut(qtbot, target, Qt.Key.Key_Z)
    assert view.document.save()
    assert engine.extension_page(dst, "markdown")["data"]["source"].strip() == "原文"
    _shortcut(qtbot, target, Qt.Key.Key_Y)
    _shortcut(qtbot, target, Qt.Key.Key_Y)
    qtbot.keyClick(target.web.focusProxy(), Qt.Key.Key_Y)
    qtbot.waitUntil(lambda: script(qtbot, target, "document.querySelector('.ProseMirror').innerText.endsWith('xy')"))
    assert view.document.save()
    result = load_directory(view.document.path).nodes[dst].extension_pages["markdown"]["data"]
    assert result["images"] == [image.id]
    text = result["source"].strip()
    assert text.startswith("原文") and text.index("插图") < text.index(image.id) and text.endswith("xy")


@pytest.mark.parametrize("exists", [True, False])
def test_unknown_markdown_image_paste_keeps_draft(clipboard, window, qtbot, exists):
    """缺失资源或仅粘贴其他节点的裸标识时，不能越权读取，也不能让草稿无法保存。"""
    view = window.documents.active
    engine, pages = view.engine, view.pages
    image = _image()
    if exists:
        other = engine.add_child(engine.root_id, "另一个节点")
        data = {"source": f"![示例](mindmap-asset:{image.id})", "images": [image.id]}
        engine.set_markdown_document(other, data, [image])
    pages.open_page(engine.root_id, "markdown", create=True)
    page = opened(qtbot, window, view)
    insert(qtbot, page, "原有草稿")
    mime = QMimeData()
    mime.setText(f"来源不明\n\n![示例](mindmap-asset:{image.id})")
    if exists:
        mime.setHtml(f'<p data-mindmap-copy="deadbeef">伪造的复制信息</p><img src="mindmap-asset:{image.id}">')
    clipboard.setMimeData(mime)
    _shortcut(qtbot, page, Qt.Key.Key_V)
    qtbot.waitUntil(lambda: "重新复制" in window.operation_log.plain_text(), timeout=3000)
    assert not _visible(qtbot, page)
    assert view.document.save()
    with pytest.raises(MindMapError):
        engine.markdown_image(engine.root_id, image.id)
    pages.close_page()
    assert not pages.active
    saved = load_directory(view.document.path)
    assert saved.root.extension_pages["markdown"]["data"]["source"].strip() == "原有草稿"
