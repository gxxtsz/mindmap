"""在真实 Qt WebEngine 中执行 Markdown 文档交互的共用辅助函数。"""

import json

import pytest
from mindmap_app.app import build_window
from mindmap_qt_editor.markdown.editor import MarkdownPage
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtWidgets import QApplication


@pytest.fixture
def window(qtbot, tmp_path):
    result = build_window(storage_dir=tmp_path / "配置", restore=False)
    qtbot.addWidget(result, before_close_func=lambda item: item.dispose())
    result.resize(1240, 840)
    result.show()
    assert result.new_document(tmp_path / "主体")
    yield result
    # pytest-qt 关闭窗口后用 deleteLater 释放控件。离屏测试没有持续运行的
    # 主事件循环，需在 QApplication 销毁前处理最后一批 WebEngine 页面。
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def script(qtbot, page, code):
    results = []
    page.web.page().runJavaScript(code, results.append)
    qtbot.waitUntil(lambda: bool(results), timeout=5000)
    return results[0]


def opened(qtbot, window, view):
    page = view.pages.page
    assert isinstance(page, MarkdownPage), window.operation_log.plain_text()
    # 通道就绪时正文还未送达。等用户能看见首帧再操作，后台标签只等通道。
    qtbot.waitUntil(lambda: (page.ready and (not page.isVisible() or page.message.isHidden()))
                    or "失败" in page.message.text(), timeout=10000)
    assert page.ready, window.operation_log.plain_text()
    return page


def insert(qtbot, page, text):
    assert script(qtbot, page, """
        document.querySelector('.ProseMirror').focus();
        document.execCommand('insertText', false, %s)
    """ % json.dumps(text))


def click_web_control(qtbot, page, selector):
    """让 WebEngine 接收实际按下和抬起事件，验证鼠标操作时选区不会被按钮抢走。"""
    point = script(qtbot, page, """
        (() => {
            const box = document.querySelector(%s)?.getBoundingClientRect()
            return box?.width && JSON.stringify([box.x + box.width / 2, box.y + box.height / 2])
        })()
    """ % json.dumps(selector))
    assert point, selector
    x, y = json.loads(point)
    qtbot.mouseClick(page.web.focusProxy(), Qt.MouseButton.LeftButton, pos=QPoint(round(x), round(y)))
