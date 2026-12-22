"""离线 Crepe 编辑器及其与单个节点之间的 Qt 通道。"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from mindmap_core import Asset, MindMapError
from mindmap_qt_render.rendering import decode_image
from PySide6.QtCore import QEventLoop, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QGridLayout, QLabel

from ..node_pages import NodePageContext, NodePageWidget
from .outline import MarkdownOutline

_INDEX = Path(__file__).parent / "static" / "index.html"
# 与 web/main.js 同步。仅在通信接口不兼容时递增，与导图文件版本无关。
_EDITOR_PROTOCOL = 1
_STARTUP_TIMEOUT_MS = 15_000


class _LocalPage(QWebEnginePage):
    """宿主只加载随应用分发的入口，防止点击链接或拖入文件后把通道交给其他页面。"""

    def acceptNavigationRequest(self, url, kind, is_main_frame):
        return is_main_frame and url == QUrl.fromLocalFile(str(_INDEX))

    def createWindow(self, kind):
        return None


class _Bridge(QObject):
    """网页可见的最小接口。只注册这个对象，避免向网页公开整个 QWidget 或导图。

    版本号标记宿主下发的整篇正文，序号只在该版本内递增。后台页允许读取本页
    资源及上报滚动位置，但所有写入都需要当前标签持有编辑权。
    """

    documentText = Signal(int, str, int, bool, int, int)
    requestSnapshot = Signal(int, int, int)
    editMode = Signal(bool, bool)
    historyCommand = Signal(int, str)
    theme = Signal(bool)
    jump = Signal(int)

    def __init__(self, page):
        super().__init__(page)
        self.page = page

    @Slot()
    @Slot(int)
    def ready(self, protocol: int = 0) -> None:
        """网页接好首帧通知和草稿请求后，携带通信版本向宿主报到。

        旧脚本仅调用无参 ready()，按版本 0 处理。校验通过前不授予编辑权，
        不下发正文，也不要求网页回传草稿，确保版本不兼容时仍能返回和关闭。
        """
        page = self.page
        if page.closed or page._failed or page.ready:
            return
        if protocol != _EDITOR_PROTOCOL:
            page.fail("Markdown 编辑器与程序版本不匹配。请返回导图，使用配套版本或重新构建编辑器。")
            return
        page._startup_timer.stop()
        page.ready = True
        self.editMode.emit(page.editable, page.standby)
        page.send_document()

    @Slot(int)
    def rendered(self, epoch):
        """正文和标题树都已生成，旧版本和故障前的回调不能撤掉提示。"""
        if self.page.accepts(epoch):
            self.page.message.hide()

    @Slot(int, str)
    def snapshotReady(self, request, payload):
        """只交给仍在等待本次取稿的调用者。超时或关页后丢弃迟到的回复。"""
        page = self.page
        if not page.closed and page._request == request and page._receive is not None:
            page._receive(payload)

    @Slot(str)
    def failed(self, message):
        """编辑器加载失败时保留原始数据，显示错误并阻止无效回写。"""
        self.page.fail("无法加载 Markdown 文档，请返回后重试。" + message)

    @Slot(int, str)
    def headings(self, epoch, encoded):
        """接收顺序排列的标题层级与纯文本，不将正文作为富文本送入原生大纲。"""
        if self.page.accepts(epoch):
            self.page.outline.set_headings(json.loads(encoded))

    @Slot(int)
    def headingSelected(self, epoch):
        """先让网页把选区移到目标标题，再交接焦点，避免首个按键落在旧选区。"""
        if self.page.accepts(epoch) and self.page.editable and self.page.outline.hasFocus():
            self.page.web.setFocus(Qt.FocusReason.OtherFocusReason)

    @Slot(int, int, int)
    def position(self, epoch, scroll, active):
        """同步本标签的滚动位置和可见章节，滚动不会产生导图编辑记录。"""
        if self.page.accepts(epoch):
            self.page.outline.highlight(active)
            if self.page.scroll != scroll:
                self.page.scroll = scroll
                self.page.context.state_changed()

    @Slot(int, int, int, int)
    def selection(self, epoch, sequence, anchor, head):
        """仅更新当前已提交正文的选区，尚未提交的正文会在草稿里携带对应位置。"""
        if self.page.accepts(epoch) and self.page.sequence == sequence:
            self.page.set_selection(anchor, head)

    @Slot(bool, bool)
    def busy(self, composing, uploading):
        """输入法候选、图片解码完成前，不允许切页或把未完成的正文标记为已保存。"""
        if self.page.closed or not self.page.ready:
            return
        self.page.is_composing = composing
        self.page.uploading = uploading
        self.page.refresh_history()
        self.page.pending_changed.emit()

    @Slot(int, bool, bool)
    def historyState(self, epoch, can_undo, can_redo):
        """只接受本次正文的历史状态，按钮和宿主菜单使用同一对动作。"""
        if self.page.accepts(epoch):
            self.page.history_available = (can_undo, can_redo)
            self.page.refresh_history()

    @Slot(int, int)
    def dirty(self, epoch, sequence):
        """只标记尚未序列化的修改，实际写入由防抖提交或显式取稿完成。"""
        page = self.page
        if page.accepts(epoch) and page.editable and sequence > page.sequence:
            page.set_pending(True)

    @Slot(str)
    def commit(self, payload):
        """接收停笔后的完整 Markdown 和引用清单，与手动取稿共用防重入校验。"""
        if self.page.editable and not self.page.closed:
            self.page.commit(payload)

    @Slot()
    def requestSave(self):
        """退出通道回调后再请求宿主保存，避免在网页发起调用时同步等待同一网页。"""
        if not self.page.closed and self.page.ready:
            QTimer.singleShot(0, self.page.context.markdown.save)

    @Slot(str, result=str)
    def addImage(self, encoded):
        """校验本地图片并暂存，返回内容标识。只有文档提交引用后才写入导图资源表。"""
        page = self.page
        if page.closed or not page.editable:
            return ""
        try:
            data = base64.b64decode(encoded, validate=True)
            _, media_type = decode_image(data)
            asset = Asset.from_bytes(data, media_type)
            page.images[asset.id] = asset
            return asset.id
        except (MindMapError, ValueError) as error:
            page.context.report(f"插入图片失败，{error}")
            return ""

    @Slot(str, result=str)
    def getImage(self, key):
        """只返回本页图片的显示数据，拒绝访问文件路径和其他节点的资源。"""
        page = self.page
        if page.closed:
            return ""
        try:
            asset = page.images.get(key) or page.context.markdown.image(key)
            # 持有不可变字节的引用，文中删除图片后 Crepe 的局部撤销仍可恢复。
            page.images[key] = asset
            return f"data:{asset.media_type};base64," + base64.b64encode(asset.data).decode("ascii")
        except (MindMapError, KeyError):
            page.context.report("文档中的图片资源不存在或无法读取")
            return ""

    @Slot(str, "QStringList")
    def copyImages(self, token, keys):
        """只允许登记本页已获授权的图片。标识本身不授予读取其他节点的权限。"""
        page = self.page
        if page.closed or not token:
            return
        resources = page.context.markdown
        try:
            images = {key: page.images.get(key) or resources.image(key) for key in keys}
        except (MindMapError, KeyError):
            page.context.report("未能复制全部图片，请检查原文中的图片后重新复制。")
            return
        resources.clipboard.token = token
        resources.clipboard.images = images

    @Slot(str, "QStringList", result=bool)
    def pasteImages(self, token, keys):
        """先验证整段图文所需的资源，再允许网页一次插入。失败时保留原文和选区。"""
        page = self.page
        if page.closed or not page.editable:
            return False
        resources = page.context.markdown
        clipboard = resources.clipboard
        copied = clipboard.images if token and token == clipboard.token else {}
        try:
            images = {key: copied.get(key) or page.images.get(key) or resources.image(key) for key in keys}
        except (MindMapError, KeyError):
            page.context.report("粘贴已取消，图片不可用。请从同一导图的原文重新复制，或单独粘贴文字。")
            return False
        page.images.update(images)
        return True

    @Slot()
    def imagePasteConflict(self):
        """图片校验期间用户已移动或替换选区，保留最新编辑内容。"""
        if not self.page.closed:
            self.page.context.report("粘贴位置已改变，已保留当前内容。请重新定位后再次粘贴。")


class MarkdownPage(NodePageWidget):
    """每个标签独立的网页、视口及大纲。业务内容经宿主事务同步给其他标签。"""

    def __init__(self, context: NodePageContext, parent):
        if not _INDEX.is_file():
            raise MindMapError("缺少编辑器资源，请在 mindmap/qt-editor/web 中执行 npm ci 和 npm run build")
        super().__init__(parent)
        self.context = context
        self.standby = False
        self.history_available = (False, False)
        self.history_actions = {}
        for key, label in (("undo", "撤销"), ("redo", "重做")):
            action = QAction(label, self)
            action.setEnabled(False)
            action.triggered.connect(lambda checked=False, command=key: self._history(command))
            self.history_actions[key] = action
        self.ready = self.closed = self.editable = self.uploading = False
        self._writing = self._dark = self._failed = False
        self._request = 0
        self._receive = None
        self.epoch = self.sequence = self.scroll = 0
        self.selection = (-1, -1)
        self.images: dict[str, Asset] = {}
        self._data = None
        self.outline = MarkdownOutline(self)
        self.outline.hide()
        self.outline.state_changed.connect(context.state_changed)
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.web = QWebEngineView(self)
        self.web.setPage(_LocalPage(self.web))
        self.web.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        layout.addWidget(self.web, 0, 0)
        # 提示与网页共用同一格，撤下时不改变可用高度或触发正文重新定位。
        self.message = QLabel("正在打开 Markdown 文档…", self)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(self.message, 0, 0)
        self.setFocusProxy(self.web)
        page = self.web.page()
        page.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
        self.bridge = _Bridge(self)
        self.outline.jump.connect(self.bridge.jump.emit)
        self.channel = QWebChannel(page)
        self.channel.registerObject("host", self.bridge)
        page.setWebChannel(self.channel)
        self.web.loadFinished.connect(self._loaded)
        self.web.renderProcessTerminated.connect(self._terminated)
        # 本地 HTML 加载成功并不代表脚本已经执行。超时只约束首次握手，
        # 不给大文档渲染或已经允许用户输入的编辑会话设置截止时间。
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.timeout.connect(self._startup_timeout)
        self._startup_timer.start(_STARTUP_TIMEOUT_MS)
        self.web.load(QUrl.fromLocalFile(str(_INDEX)))

    def _startup_timeout(self):
        if not self.ready:
            self.fail("Markdown 编辑器启动超时，请返回导图后重试。")

    def _loaded(self, ok):
        if not ok and not self.closed:
            self.fail("加载本地 Markdown 编辑器失败，请检查安装文件")

    def _terminated(self, *_):
        if not self.closed:
            self.fail("编辑器进程已停止，无法读取尚未提交的修改")

    def fail(self, message):
        """保留上次成功提交的文档及待保存状态，向用户说明编辑器故障。"""
        if self.closed or self._failed:
            return
        self._startup_timer.stop()
        self._failed = True
        self.ready = False
        self.web.setEnabled(False)
        self.refresh_history()
        self.message.setText(message)
        self.message.show()
        self.context.report(message)

    def accepts(self, epoch):
        """检查网页回调是否仍属于本次载入，避免撤销或外部同步后迟到的旧回调。"""
        return not self.closed and self.ready and epoch == self.epoch

    def set_pending(self, value):
        """只在草稿状态变化时通知常驻状态栏，避免每次按键刷新整个宿主。"""
        if self.pending != value:
            self.pending = value
            self.pending_changed.emit()

    def set_data(self, data):
        """外部更新替换正文并保持阅读位置。本页提交的同步回显不重置光标或历史。"""
        if self._data == data:
            return
        self._data = data
        if not self._writing:
            self.selection = (-1, -1)
            if self.ready:
                self.send_document()

    def set_selection(self, anchor, head):
        """保留选区方向，光标移动只触发标签现场保存。"""
        if self.selection != (anchor, head):
            self.selection = (anchor, head)
            self.context.state_changed()

    def send_document(self):
        """开始新版本，连同该标签的阅读位置和主题下发。编辑权独立于正文版本。"""
        self.epoch += 1
        self.sequence = 0
        self.history_available = (False, False)
        self.refresh_history()
        self.set_pending(False)
        self.bridge.documentText.emit(
            self.epoch, self._data["source"], self.scroll, self._dark, *self.selection)

    def refresh_history(self):
        """历史耗尽时停止，不能回退到隐藏的画布历史。"""
        enabled = self.ready and self.editable and not (self.closed or self.is_composing or self.uploading)
        for action, available in zip(self.history_actions.values(), self.history_available, strict=True):
            action.setEnabled(enabled and available)

    def _history(self, command):
        if not self.closed and self.history_actions[command].isEnabled():
            self.bridge.historyCommand.emit(self.epoch, command)

    def set_editable(self, editable, *, standby=False):
        """区分只读文档和点击即可获得编辑权的非活动分屏。"""
        if (editable, standby) != (self.editable, self.standby):
            self.editable = editable
            self.standby = standby
            self.refresh_history()
            if self.ready:
                self.bridge.editMode.emit(editable, standby)

    def apply_theme(self):
        """与宿主编辑区同步明暗主题，不重新装载文档。"""
        background = self.context.theme_color("editor-bg")
        self._dark = background.lightness() < 128
        muted = self.context.theme_color("text-muted")
        self.message.setStyleSheet(f"background: {background.name()}; color: {muted.name()};")
        if self.ready:
            self.bridge.theme.emit(self._dark)

    def _reject_input(self, message: str) -> bool:
        """让直接保存和画布导航显示同一失败原因，避免被默认的输入法提示覆盖。"""
        self.input_error = message
        self.context.report(message)
        return False

    def commit(self, payload) -> bool:
        """将同一次编辑产生的源码和图片写为一笔历史。失败时保留草稿及暂存图片供重试。"""
        try:
            draft = json.loads(payload)
            if draft.get("busy") or self.is_composing or self.uploading:
                return self._reject_input("请先完成输入或等待图片插入")
            if not self.accepts(draft["epoch"]) or not self.editable:
                return False
            if draft["sequence"] < self.sequence:
                return True
            self.scroll = draft["scroll"]
            if draft["sequence"] == self.sequence:
                self.set_selection(*draft["selection"])
                return True
            data = {"source": draft["source"], "images": draft["images"]}
            previous_images = set(self._data["images"])
            added = [key for key in data["images"] if key not in previous_images]
            if any(key not in self.images for key in added):
                raise MindMapError("找不到新插入的图片，请撤销插入或移除图片后重新复制。")
            new = [self.images[key] for key in added]
            if data != self._data:
                self._writing = True
                try:
                    self.context.markdown.commit(data, new)
                    self._data = data
                finally:
                    self._writing = False
            self.sequence = draft["sequence"]
            self.set_selection(*draft["selection"])
            self.set_pending(False)
            return True
        except (TypeError, ValueError, MindMapError, KeyError) as error:
            self.set_pending(True)
            return self._reject_input(f"Markdown 文档提交失败，{error}")

    def flush_input(self) -> bool:
        """在保存、关页和转交编辑权前取回最新事务，包括尚未来得及发送 dirty 的按键。

        网页在独立进程运行。只等待一次读取且排除新的用户操作，超时或仍在组合输入
        时返回失败，禁止将空值误当成空文档。迟到回调不会自行写入导图。
        """
        self.input_error = None
        if self.closed or not self.editable or not self.ready:
            if self.pending:
                return self._reject_input("Markdown 文档仍有未提交的修改，已保留当前页面")
            return True
        if self._receive is not None or self._writing:
            return self._reject_input("正在提交 Markdown 草稿，请稍后重试")
        try:
            result = []
            loop = QEventLoop()
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)

            def receive(payload):
                result.append(payload)
                loop.quit()

            self._request += 1
            self._receive = receive
            self.bridge.requestSnapshot.emit(self._request, self.epoch, self.sequence)
            timer.start(3000)
            if not result:
                loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            timer.stop()
            if not result or not result[0]:
                return self._reject_input("暂时无法读取 Markdown 草稿，已保留当前页面，请稍后重试")
            committed = self.commit(result[0])
            if not committed and self.input_error is None:
                return self._reject_input("Markdown 文档已更新，请重新确认草稿")
            return committed
        finally:
            self._receive = None

    def _source_digest(self):
        return hashlib.sha256(self._data["source"].encode()).hexdigest()

    def capture_state(self):
        """保存标签视口，选区绑定正文摘要以免重开后套用旧选区。"""
        state = {"scroll": self.scroll, **self.outline.capture_state()}
        if self.selection != (-1, -1):
            state["selection"] = list(self.selection)
            state["selection_source"] = self._source_digest()
        return state

    def restore_state(self, state):
        """兼容没有视口信息的旧会话，首次渲染后由网页自动限制滚动范围。"""
        if isinstance(state.get("scroll"), int):
            self.scroll = max(0, min(2**31 - 1, state["scroll"]))
        self.selection = (-1, -1)
        selection = state.get("selection")
        if (isinstance(selection, list) and len(selection) == 2
                and all(type(pos) is int and 0 <= pos < 2**31 for pos in selection)
                and state.get("selection_source") == self._source_digest()):
            self.selection = tuple(selection)
        self.outline.restore_state(state)

    def dispose(self):
        """先拒绝迟到回调，再由网页随控件一起释放通信通道和大纲。"""
        self.closed = True
        self._startup_timer.stop()
        self.outline.close_popups()
        # 通道以 QWebEnginePage 为父对象。启动超时或快速切页时，渲染进程
        # 可能仍在连接通道，此时主动解绑会与初始化交错，交由父对象统一销毁。
        self.images.clear()
        self.outline.deleteLater()
