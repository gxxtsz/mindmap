"""可嵌套分屏的编辑器标签容器；文档与工具窗都使用稳定 token 进行迁移。"""

from uuid import uuid4

from PySide6.QtCore import QEvent, QObject, QPoint, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QHBoxLayout, QMenu, QTabBar, QTabWidget, QToolBar, QWidget
from shiboken6 import isValid

from .controls import DockSplitter, IconButton, _CardCorners
from .models import DockTarget


class _EditorReparentFocusGuard(QObject):
    """仅屏蔽分割层级调整期间的临时失焦，避免业务输入框误提交当前草稿。

    过滤器只在同步重挂当前焦点控件的祖先时安装，恢复焦点后立即移除；正常
    的用户切换、关闭和输入法事件继续由业务控件处理，不绑定任何具体编辑器。
    """

    def eventFilter(self, watched, event):
        return event.type() == QEvent.Type.FocusOut


class _EditorCloseButton(IconButton):
    """页签栏拥有的关闭入口；保留控件及占位，只按交互状态切换图形。

    bar 为所属 EditorTabBar，title 只用于提示及无障碍名称。不拥有文档，关闭仍
    由编辑组按稳定 token 提交，业务的关闭确认、控件所有权和生命周期保持不变。
    """

    def __init__(self, bar, title):
        super().__init__(bar.group.manager, symbol="close", tooltip=f"关闭 {title}", parent=bar)
        self.bar = bar
        self._revealed = False
        self.setFixedSize(18, 18)

    def set_revealed(self, value):
        """仅改变绘制，不调用 hide 或改变尺寸，避免悬停时页签宽度跳动。"""
        if self._revealed != value:
            self._revealed = value
            self.update()

    def paintEvent(self, event):
        if self._revealed:
            super().paintEvent(event)

    def enterEvent(self, event):
        super().enterEvent(event)
        self.bar._hovered_index = self.bar.tabAt(self.mapTo(self.bar, self.rect().center()))
        self.bar._update_close_buttons()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.bar._hovered_index = -1
        self.bar._update_close_buttons()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.bar._update_close_buttons()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.bar._update_close_buttons()


class EditorTabBar(QTabBar):
    """文档卡片内的页签栏；Qt 继续处理标签文字、图标、滚动、键盘及拖动排序。"""

    def __init__(self, group):
        super().__init__(group)
        self.group = group
        self.press = QPoint()
        self.pressed_index = -1
        self._hovered_index = -1
        self.setObjectName(f"editor_tabs_{group.group_id}")
        self.setMouseTracking(True)
        self.setMovable(True)
        self.setExpanding(False)
        self.setDrawBase(False)
        self.setElideMode(Qt.TextElideMode.ElideRight)
        self.setIconSize(QSize(14, 14))
        self.setProperty("activeGroup", False)
        self.currentChanged.connect(lambda *_: self._update_close_buttons())
        self.tabMoved.connect(self._tabs_moved)

    def refresh_theme(self):
        """应用满高扁平标签；活动页与正文同色，仅底线强调选中，不影响业务标签控件。"""
        theme = self.group.manager.theme
        if self.minimumHeight() != theme.editor_header_height or self.maximumHeight() != theme.editor_header_height:
            self.setFixedHeight(theme.editor_header_height)
        font = self.font()
        size = 12 if theme.compact else 13
        if font.pixelSize() != size or font.bold():
            font.setPixelSize(size)
            font.setBold(False)
            self.setFont(font)
        selector = f"QTabBar#{self.objectName()}"
        stylesheet = f"""
            {selector} {{ background:transparent; border:0; }}
            {selector}::tab {{ background:transparent; color:{theme.css('text-muted')};
                margin:0; padding:0 12px; border:0; border-radius:0;
                border-bottom:2px solid transparent; }}
            {selector}::tab:hover {{ background:{theme.css('toolbar-bg-hovered')}; }}
            {selector}::tab:selected {{ background:{theme.css('editor-bg')};
                color:{theme.css('text-default')}; border-bottom-color:{theme.css('editor-border')}; }}
            {selector}[activeGroup="true"]::tab:selected {{
                border-bottom-color:{theme.css('control-brand-border')}; }}
        """
        # 普通工具切换也会刷新宿主，相同样式无需再次触发 Qt 样式重排。
        if self.styleSheet() != stylesheet:
            self.setStyleSheet(stylesheet)
        self.updateGeometry()
        self._update_close_buttons()
        self.update()

    def tabSizeHint(self, index):
        size = super().tabSizeHint(index)
        # 标签撑满整行；所有状态预留相同的两像素底线，切换和悬停时文字不会上下跳动。
        return QSize(size.width(), self.group.manager.theme.editor_header_height)

    def sync_group_activity(self) -> None:
        """仅高亮当前接收全局命令的分屏，同时保留各组自己的标签选择。"""
        token = self.tabData(self.currentIndex()) if self.currentIndex() >= 0 else None
        active = token == self.group.manager.active_document_id
        if self.property("activeGroup") != active:
            self.setProperty("activeGroup", active)
            self.setAccessibleDescription("活动分屏" if active else "编辑器分屏")
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()

    def _update_close_buttons(self):
        """选中、鼠标悬停或键盘聚焦时绘制关闭图形；所有按钮始终保留固定占位。"""
        for index in range(self.count()):
            button = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if isinstance(button, _EditorCloseButton):
                button.set_revealed(index in (self.currentIndex(), self._hovered_index) or button.hasFocus())

    def _tabs_moved(self, *_):
        self._hovered_index = -1
        self._update_close_buttons()

    def tabRemoved(self, index):
        super().tabRemoved(index)
        self._hovered_index = -1
        self._update_close_buttons()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._hovered_index = self.tabAt(event.position().toPoint())
        self._update_close_buttons()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._hovered_index = -1
        self._update_close_buttons()

    def mousePressEvent(self, event):
        self.press = event.position().toPoint()
        self.pressed_index = self.tabAt(self.press)
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and self.pressed_index >= 0:
            token = self.tabData(self.pressed_index)
            if token in self.group.manager.documents:
                # 同组已选标签不会发出 currentChanged，显式激活命中的文档及其正文。
                self.group.manager.activate_document(token)

    def mouseMoveEvent(self, event):
        point = event.position().toPoint()
        self._hovered_index = self.tabAt(point)
        self._update_close_buttons()
        if event.buttons() & Qt.MouseButton.LeftButton and self.pressed_index >= 0 and (point - self.press).manhattanLength() >= QApplication.startDragDistance() and not self.rect().adjusted(0, -8, 0, 8).contains(point):
            token = self.tabData(self.pressed_index)
            self.pressed_index = -1
            if token:
                self.group.manager.start_document_drag(token, self, self.press)
                return
        super().mouseMoveEvent(event)

    def contextMenuEvent(self, event):
        """按命中的稳定标签标识构建菜单，执行目录操作前不激活其他文档。"""
        index = self.currentIndex() if event.reason() == event.Reason.Keyboard else self.tabAt(event.pos())
        if index < 0:
            return
        token = self.tabData(index)
        menu = QMenu(self)
        document = self.group.manager.documents.get(token)
        if document is not None:
            if document.get("on_duplicate") is not None:
                menu.addAction("复制标签", lambda: self.group.manager.duplicate_document(token))
            if document.get("on_open_directory") is not None:
                # 只捕获标签标识，不缓存路径；另存为和分屏迁移后仍由宿主读取最新位置。
                action = menu.addAction("打开所在文件夹", lambda: self.group.manager.open_document_directory(token))
                action.setIcon(self.group.manager.theme.icon("open-directory"))
                action.setProperty("desktop_icon", "open-directory")
            if document.get("on_duplicate") is not None or document.get("on_open_directory") is not None:
                menu.addSeparator()
        menu.addAction("关闭", lambda: self.group.close_token(token))
        menu.addAction("关闭本组其他标签", lambda: self.group.close_others(token)).setEnabled(self.group.count() > 1)
        menu.addSeparator()
        move = menu.addMenu("移到新分屏")
        move.setEnabled(self.group.count() > 1)
        for label, orientation in (("右侧", Qt.Orientation.Horizontal), ("下方", Qt.Orientation.Vertical)):
            move.addAction(label, lambda checked=False, axis=orientation: self.group.area.split_token(token, axis))
        if document is not None and document.get("on_duplicate") is not None:
            duplicate = menu.addMenu("在新分屏打开同一文档")
            for label, orientation in (("右侧", Qt.Orientation.Horizontal), ("下方", Qt.Orientation.Vertical)):
                duplicate.addAction(label, lambda checked=False, axis=orientation:
                                    self.group.area.split_copy(token, axis))
        try:
            menu.exec(event.globalPos())
        finally:
            if isValid(menu):
                menu.deleteLater()


class EditorGroup(QTabWidget):
    """一个分屏对应一张文档卡片，页签栏与正文共享背景和外部圆角。

    area 拥有组，组拥有 Qt 页签容器和关闭按钮；文档内容仍由管理器登记并迁移。
    外观更新不创建、关闭或复制文档，不向布局快照增加呈现字段。
    """

    def __init__(self, area, group_id=None):
        super().__init__()
        self.area = area
        self.manager = area.manager
        self.group_id = group_id or uuid4().hex[:8]
        self._empty_widget = None
        self.setObjectName(f"editor_group_{self.group_id}")
        self.setTabBar(EditorTabBar(self))
        # 角部控件交给 QTabWidget 分配空间，长标题仍可使用原生标签滚动按钮，
        # 无需覆盖页签或在文档正文内增加第二行工具栏。动作本身仍由业务持有。
        self._document_actions = QToolBar("文档操作", self)
        self._document_actions.setObjectName(f"editor_actions_{self.group_id}")
        self._document_actions.setAccessibleName("当前文档操作")
        self._document_actions.setMovable(False)
        self._document_actions.setFloatable(False)
        self._document_actions.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._document_actions.setIconSize(QSize(18, 18))
        self.setCornerWidget(self._document_actions, Qt.Corner.TopRightCorner)
        self._document_actions.hide()
        self.setDocumentMode(True)
        # QTabWidget 开启文档模式会重新打开 QTabBar 的原生底线，必须在其后关闭，
        # 否则深色卡片仍会出现由平台调色板绘制的亮边。
        self.tabBar().setDrawBase(False)
        self.setMinimumSize(180, 120)
        self.setAcceptDrops(True)
        self.currentChanged.connect(self._current_changed)
        self.tabBar().tabMoved.connect(lambda *_: self.manager.schedule_save())
        self._corners = _CardCorners(self, self.manager)
        self.refresh_theme()

    def refresh_theme(self):
        """刷新本组的圆角、页签与语义图标，保留选择、顺序和业务 QWidget 实例。"""
        self.tabBar().refresh_theme()
        theme = self.manager.theme
        self._document_actions.setFixedHeight(theme.editor_header_height)
        selector = f"QToolBar#{self._document_actions.objectName()}"
        stylesheet = f"""
            {selector} {{ background:transparent; border:0; spacing:3px; padding:0 6px; }}
            {selector} QToolButton {{ background:transparent; color:{theme.css('text-muted')};
                border:1px solid transparent; border-radius:5px; padding:3px; }}
            {selector} QToolButton:hover {{ background:{theme.css('toolbar-bg-hovered')}; }}
            {selector} QToolButton:pressed, {selector} QToolButton:checked {{
                background:{theme.css('toolbar-selected-bg-active')}; }}
            {selector} QToolButton:focus {{ border-color:{theme.css('control-brand-border')}; }}
        """
        if self._document_actions.styleSheet() != stylesheet:
            self._document_actions.setStyleSheet(stylesheet)
        self._sync_document_actions()
        for index in range(self.count()):
            token = self.tabBar().tabData(index)
            spec = self.manager.specs.get(token[5:]) if isinstance(token, str) and token.startswith("tool:") else None
            document = self.manager.documents.get(token)
            if spec is not None or document is not None:
                self.setTabIcon(index, self.manager.theme.icon(spec.icon if spec else document["icon"], 14))
        self._corners.refresh()
        self.update()

    def _sync_document_actions(self):
        """复用当前文档的动作；切换到工具标签或空组时完整释放角部占位。"""
        token = self.tabBar().tabData(self.currentIndex()) if self.currentIndex() >= 0 else None
        self.tabBar().sync_group_activity()
        document = self.manager.documents.get(token)
        actions = document.get("header_actions", ()) if document else ()
        if self._document_actions.actions() != list(actions):
            self._document_actions.clear()
            self._document_actions.addActions(actions)
            for action in actions:
                button = self._document_actions.widgetForAction(action)
                # 允许 Tab 键访问，同时避免鼠标点击夺走业务输入控件的焦点。
                button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                button.setAccessibleName(action.text())
                button.setAccessibleDescription(action.toolTip())
        self._document_actions.setVisible(bool(actions))

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.manager.theme.color("editor-bg"))
        # 只在整张编辑器卡片外侧绘制圆角；标签栏与正文平直相接，细线延伸到左右边缘。
        theme = self.manager.theme
        # 没有真实标签时不绘制空标签栏，宿主提供的欢迎页可覆盖完整编辑区域。
        if self.count():
            painter.fillRect(0, 0, self.width(), self.tabBar().height(), theme.color("editor-header-bg"))
            painter.fillRect(0, self.tabBar().height() - 1, self.width(), 1, theme.color("editor-border"))

    def add_token(self, token, widget, title, icon=None, index=-1):
        """迁移时先从旧标签容器移除，再添加同一个 QWidget，绝不复制业务内容。"""
        old = self.area.find_token(token)
        if old:
            old_group, old_index = old
            if old_group is self:
                self.setCurrentIndex(old_index)
                return
            old_group.removeTab(old_index)
        index = self.count() if index < 0 else min(index, self.count())
        inserted = self.insertTab(index, widget, icon or self.manager.theme.icon("document", 14), title)
        self.tabBar().setTabData(inserted, token)
        close = _EditorCloseButton(self.tabBar(), title)
        close.clicked.connect(lambda: self.close_token(token))
        self.tabBar().setTabButton(inserted, QTabBar.ButtonPosition.RightSide, close)
        if token in self.manager.documents:
            self.setTabToolTip(inserted, self.manager.documents[token]["tooltip"])
        self.setCurrentIndex(inserted)
        # insertTab 可能先发出 currentChanged，彼时稳定 token 尚未写入，需补同步。
        self._sync_document_actions()
        self.tabBar()._update_close_buttons()
        self._sync_empty()
        if token in self.manager.documents:
            self.manager._set_active_document(token)
        widget.show()

    def set_close_label(self, index: int, title: str) -> None:
        """标签改名后同步关闭按钮的提示和无障碍名称，不重新创建按钮。"""
        button = self.tabBar().tabButton(index, QTabBar.ButtonPosition.RightSide)
        if button is not None:
            button.setToolTip(f"关闭 {title}")
            button.setAccessibleName(button.toolTip())

    def close_token(self, token):
        if token.startswith("tool:"):
            self.manager.hide(token[5:])
        else:
            self.manager.close_document(token)

    def close_others(self, token):
        """批量文档先完成全部保存检查，再关闭页面；检查失败时连工具标签也不隐藏。"""
        others = [self.tabBar().tabData(index) for index in range(self.count())
                  if self.tabBar().tabData(index) != token]
        if self.manager.close_documents([other for other in others if other in self.manager.documents]):
            for other in others:
                if other.startswith("tool:"):
                    self.manager.hide(other[5:])

    @property
    def empty_widget(self) -> QWidget | None:
        """只读取得当前空分组占位控件；没有配置工厂时返回 None。

        控件由本分组拥有，其可见性及几何由标签数量管理。宿主可以调用业务控件
        自己的公开刷新方法，但不得销毁、重设父对象或向其中写入文档标识。
        此查询不创建页面、不切换标签、不修改布局快照，必须在 GUI 线程调用。
        """
        return self._empty_widget

    def set_empty_widget(self, factory):
        """宿主提供空白页工厂；空白页仅是装饰控件，不注册文档、不进入快照。"""
        if self._empty_widget is not None:
            self._empty_widget.hide()
            self._empty_widget.deleteLater()
        self._empty_widget = factory() if factory else None
        if self._empty_widget is not None:
            self._empty_widget.setParent(self)
        self._sync_empty()

    def _sync_empty(self):
        if self._empty_widget is not None:
            self._empty_widget.setGeometry(self.rect())
            self._empty_widget.setVisible(self.count() == 0)
            if not self.count():
                self._empty_widget.raise_()
            self._corners.refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_empty()

    def _current_changed(self, index):
        self._sync_document_actions()
        self._sync_empty()
        if index < 0 or self.manager.refreshing:
            return
        token = self.tabBar().tabData(index)
        if isinstance(token, str) and token.startswith("tool:"):
            self.manager.mark_active(token[5:])
        elif token in self.manager.documents:
            self.manager._set_active_document(token)
        self.manager.schedule_save()

    def dragEnterEvent(self, event):
        if self.manager.decode_drag(event.mimeData()):
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        data = self.manager.decode_drag(event.mimeData())
        if data:
            if data["kind"] == "tool":
                host = self.area.host
                point = self.mapTo(host, event.position().toPoint())
                target, rect, caption = host.drop_target(point)
                if event.position().y() <= self.tabBar().height() + 4:
                    rect = self.geometry()
                    rect.moveTopLeft(self.mapTo(host, QPoint()))
                    caption = "作为编辑器标签"
                host.preview.present(rect, caption)
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.area.host.preview.hide()

    def dropEvent(self, event):
        data = self.manager.decode_drag(event.mimeData())
        if not data:
            return
        index = self.tabBar().tabAt(self.tabBar().mapFrom(self, event.position().toPoint()))
        if data["kind"] == "tool":
            # 编辑器正文也必须允许边缘停靠；仅标签栏命中优先解释为编辑器标签。
            host = self.area.host
            target, _, _ = host.drop_target(self.mapTo(host, event.position().toPoint()))
            if event.position().y() <= self.tabBar().height() + 4 or target.position == "editor":
                target = DockTarget("editor", host.host_id, index, self.group_id)
            self.manager.move(data["id"], target)
        else:
            self.manager.move_document(data["id"], self.area.host.host_id, self.group_id, index)
            self.manager.activate_document(data["id"])
        self.area.host.preview.hide()
        event.acceptProposedAction()


class EditorArea(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.manager = host.manager
        self._empty_widget_factory = None
        self.setObjectName(f"editor_{host.host_id}")
        # 关闭按钮只接受键盘聚焦。外层若接受点击聚焦，Qt 会在按下按钮时
        # 先把焦点移到这里，关闭逻辑就无法区分原本在正文还是在侧栏输入。
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.root = self._new_splitter(Qt.Orientation.Horizontal)
        self._layout.addWidget(self.root)
        self.groups = []
        self._new_group(parent=self.root)

    def _new_group(self, parent=None, group_id=None):
        group = EditorGroup(self, group_id)
        if self._empty_widget_factory:
            group.set_empty_widget(self._empty_widget_factory)
        self.groups.append(group)
        if parent:
            parent.addWidget(group)
        return group

    def _new_splitter(self, orientation):
        splitter = DockSplitter(orientation, self.manager)
        splitter.splitterMoved.connect(self.manager.schedule_save)
        return splitter

    def set_empty_widget_factory(self, factory):
        """为空分组提供独立占位页；操作结束后仅在整个编辑区为空时保留一组。"""
        self._empty_widget_factory = factory
        for group in self.groups:
            group.set_empty_widget(factory)

    def _prune_empty_groups(self):
        """在关闭、迁移或恢复完成后回收空分屏，保留唯一的欢迎页承载组。

        调用前必须已将业务控件迁入目标组或停车容器；标签移除信号以及工具
        刷新中途会出现临时空组，不能在这些时机回收。只销毁空容器和多余的
        分割器，保留所有剩余页面、分组标识及相邻分屏的相对尺寸。布局信号
        与持久化仍由调用方在完整操作结束时统一处理。
        """
        retained = next((group for group in self.groups if group.count()), self.groups[0])
        removed_ids = set()
        for group in list(self.groups):
            if group.count() or group is retained:
                continue
            parent = group.parentWidget()
            sizes = parent.sizes()
            sizes.pop(parent.indexOf(group))
            self.groups.remove(group)
            removed_ids.add(group.group_id)
            group.hide()
            group.setParent(self.manager.parking)
            group.deleteLater()
            parent.setSizes(sizes)

        def collapse(splitter):
            """自底向上提升唯一子节点，避免空分支或单子分支残留无效手柄。"""
            for branch in [splitter.widget(index) for index in range(splitter.count())]:
                if not isinstance(branch, DockSplitter):
                    continue
                collapse(branch)
                if branch.count() > 1:
                    continue
                index = splitter.indexOf(branch)
                sizes = splitter.sizes()
                remaining = branch.widget(0) if branch.count() else None
                focus = QApplication.focusWidget()
                restore_focus = focus is not None and branch.isAncestorOf(focus)
                guard = _EditorReparentFocusGuard() if restore_focus else None
                if guard is not None:
                    focus.installEventFilter(guard)
                try:
                    if remaining is not None:
                        # 先交还内容归属，再销毁外层分割器，避免 Qt 级联删除仍在使用的组。
                        splitter.replaceWidget(index, remaining)
                    branch.hide()
                    branch.setParent(self.manager.parking)
                    branch.deleteLater()
                    if remaining is not None:
                        remaining.show()
                    else:
                        sizes.pop(index)
                    # 替换单子分支不改变其在父层所占份额，其他分屏的比例继续保留。
                    splitter.setSizes(sizes)
                finally:
                    if guard is not None:
                        # 单纯恢复键盘焦点不足以保留原地草稿，须在保护期间完成恢复。
                        focus.setFocus(Qt.FocusReason.OtherFocusReason)
                        focus.removeEventFilter(guard)

        collapse(self.root)
        # 隐藏工具可能记住刚被回收的组；更新返回位置，确保重新打开及快照引用有效。
        for state in self.manager.states.values():
            if state.host_id == self.host.host_id and state.editor_group in removed_ids:
                state.editor_group = retained.group_id
        for state in self.manager._pending_tool_states.values():
            if state.get("host_id") == self.host.host_id and state.get("editor_group") in removed_ids:
                state["editor_group"] = retained.group_id

    def group(self, group_id=""):
        return next((group for group in self.groups if group.group_id == group_id), self.groups[0])

    def find_token(self, token):
        for host in self.manager.hosts.values():
            for group in host.editor.groups:
                for index in range(group.count()):
                    if group.tabBar().tabData(index) == token:
                        return group, index
        return None

    def split_token(self, token, orientation):
        """把同组标签移到新分屏；唯一标签保持原位，避免生成随即需要回收的空组。"""
        location = self.find_token(token)
        if not location:
            return
        original, index = location
        if original.count() < 2:
            return
        parent = original.parentWidget()
        while not isinstance(parent, DockSplitter):
            parent = parent.parentWidget()
        position = parent.indexOf(original)
        branch = self._new_splitter(orientation)
        original.setParent(None)
        parent.insertWidget(position, branch)
        branch.addWidget(original)
        group = self._new_group(parent=branch)
        if token.startswith("tool:"):
            self.manager.move(token[5:], DockTarget("editor", self.host.host_id, -1, group.group_id))
        else:
            self.manager.move_document(token, self.host.host_id, group.group_id)
            self.manager.activate_document(token)
        branch.setSizes([500, 500])
        self.manager.schedule_save()

    def split_copy(self, token: str, orientation: Qt.Orientation) -> None:
        """让编辑器复制命中文档的视图，再将新视图移入分屏。

        原标签及其位置由宿主保留。取消或未登记新的活动视图时不创建空分屏。
        """
        existing = set(self.manager.documents)
        if self.manager.duplicate_document(token):
            copy = self.manager.active_document_id
            if copy not in existing:
                self.split_token(copy, orientation)

    def snapshot(self):
        def walk(widget):
            if isinstance(widget, EditorGroup):
                return {"kind": "tabs", "id": widget.group_id, "tokens": [widget.tabBar().tabData(n) for n in range(widget.count())], "current": widget.currentIndex()}
            return {"kind": "split", "orientation": "horizontal" if widget.orientation() == Qt.Orientation.Horizontal else "vertical", "sizes": widget.sizes(), "children": [walk(widget.widget(n)) for n in range(widget.count())]}
        return walk(self.root)

    def refresh_theme(self):
        """统一更新嵌套分割器间距及每张文档卡片的外观，不改变分屏树和内部比例。"""
        self.root.refresh_theme()
        for splitter in self.root.findChildren(DockSplitter):
            splitter.refresh_theme()
        for group in self.groups:
            group.refresh_theme()

    def restore_structure(self, data):
        """重建容器树前把文档放入停车容器，防止删除旧分屏时级联销毁内容。"""
        for group in self.groups:
            while group.count():
                page = group.widget(0)
                group.removeTab(0)
                page.hide()
                page.setParent(self.manager.parking)
        self.groups.clear()
        old_root = self.root
        self._layout.removeWidget(old_root)
        old_root.hide()
        old_root.setParent(None)
        old_root.deleteLater()
        def build(node):
            if node.get("kind") == "tabs":
                group = self._new_group(group_id=str(node.get("id", uuid4().hex[:8])))
                group._restore_tokens = list(node.get("tokens", []))
                group._desired_order = list(group._restore_tokens)
                group._restore_current = int(node.get("current", 0))
                tokens = node.get("tokens", [])
                current = group._restore_current
                group._desired_selection = tokens[current] if 0 <= current < len(tokens) else ""
                return group
            orientation = Qt.Orientation.Vertical if node.get("orientation") == "vertical" else Qt.Orientation.Horizontal
            split = self._new_splitter(orientation)
            for child in node.get("children", [])[:16]:
                split.addWidget(build(child))
            if node.get("sizes"):
                split.setSizes(node["sizes"])
            return split
        restored = build(data)
        if isinstance(restored, EditorGroup):
            self.root = self._new_splitter(Qt.Orientation.Horizontal)
            self.root.addWidget(restored)
        else:
            self.root = restored
        self._layout.addWidget(self.root)
        if not self.groups:
            self._new_group(parent=self.root)

    def restore_documents(self):
        for group in self.groups:
            for token in getattr(group, "_restore_tokens", []):
                if token in self.manager.documents:
                    doc = self.manager.documents[token]
                    group.add_token(token, doc["widget"], doc["title"], self.manager.theme.icon(doc["icon"], 14))
            current = getattr(group, "_restore_current", 0)
            if group.count():
                group.setCurrentIndex(min(current, group.count() - 1))
