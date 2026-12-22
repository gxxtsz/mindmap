"""状态协调器：原子迁移、焦点语义、主窗口内拖放与版本化布局持久化。"""

import copy
import json
import re
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import asdict, fields
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QEvent, QMimeData, QObject, QStandardPaths, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QDrag, QKeySequence
from PySide6.QtWidgets import QApplication, QMenu, QTabBar, QTabWidget, QWidget
from shiboken6 import isValid

from ...storage import JsonLayoutStore
from .._window_placement import capture_window_placement, restore_window_placement
from .models import (
    MODE_LABELS,
    POSITION_LABELS,
    DockPosition,
    DockTarget,
    DocumentSpec,
    LayoutSettings,
    ToolState,
    ToolWindowSpec,
    ViewMode,
    default_region_sizes,
)
from .panels import ToolPanel
from .theme import Theme

MIME_TYPE = "application/x-mindmap-dock-v1"


class DockManager(QObject):
    """公共协调接口；所有方法应在 QApplication 所在主线程调用。

    工具内容与其 ToolPanel 持续保留，布局只是状态快照。保存动作只写应用专属
    配置目录；注册工厂不进入 JSON，也不执行持久化文件中的任何代码。
    """

    layout_changed = Signal()
    active_changed = Signal(str)
    theme_changed = Signal(str)
    message = Signal(str)
    tool_failed = Signal(str, str)
    tool_registered = Signal(str)
    tool_unregistered = Signal(str)
    document_closed = Signal(str)
    document_activated = Signal(str)

    def __init__(self, storage_dir=None, parent=None, *, application_id="mindmap",
                 theme=None, layout_store=None,
                 shortcut_context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
                 preserve_open_documents=False, remember_window_placement=False):
        """创建独立会话，可注入主题和存储；不会修改应用全局样式。

        application_id 是配置目录的稳定标识，不能包含路径分隔符。默认快捷键仅在
        本组件内部生效；完整导图桌面可以显式选择 WindowShortcut。
        preserve_open_documents 默认关闭，恢复快照时按记录控制文档可见状态；
        多文件宿主启用后只恢复容器布局，保留全部当前文档及逻辑活动文档，忽略
        快照中已不存在的文档标识。该策略不负责重开文件或序列化业务内容。
        remember_window_placement 供独立桌面宿主启用，将主窗口位置与显示状态
        一并写入会话，并在 load_session 时恢复。恢复默认停靠布局不移动主窗口。
        """
        super().__init__(parent)
        if QApplication.instance() is None:
            raise RuntimeError("请先创建 QApplication，再创建 DockManager")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", application_id):
            raise ValueError("应用标识只能包含字母、数字、点、连字符和下划线")
        self.application_id = application_id
        self.shortcut_context = shortcut_context
        self.specs = {}
        self.states = {}
        # 上下文暂停仅影响本次运行的呈现与入口，不写入用户的面板布局偏好。
        self._suspended_tools = set()
        self.panels = {}
        self.hosts = {}
        self.documents = {}
        self.active_document_id = ""
        self.preserve_open_documents = preserve_open_documents
        self.remember_window_placement = remember_window_placement
        self._closing_documents = False
        # 可选的文档级批量决策。宿主据此合并同文件多视图的保存和关闭询问；
        # 仅在全部检查通过后，本层才实际移除标签。独立使用时沿用逐标签回调。
        self.close_guard = None
        self._last_editor = {}
        self.actions = {}
        self.settings = LayoutSettings()
        self.theme = theme or Theme()
        self._pending_tool_states = {}
        self.parking = QWidget()
        self.parking.setObjectName("dock_content_parking")
        self.parking.hide()
        self.active_id = ""
        self.refreshing = False
        self._layout_refresh_depth = 0
        self._layout_refresh_pending = False
        self.closing = False
        self._dragging = False
        self.session_token = uuid4().hex
        self._default_snapshot = None
        self._session_save_depth = 0
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(250)
        self._save_timer.timeout.connect(self.save_session)
        # 独立停靠组件按应用标识隔离布局；完整产品通过 layout_store 注入统一会话。
        # 显式传入 storage_dir 时完全使用宿主指定目录，不访问默认配置位置。
        root = (
            Path(storage_dir) if storage_dir is not None else
            Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericConfigLocation))
            / application_id
        )
        self.storage_dir = root
        self.storage_file = root / "dock-layout-v1.json"
        self.layout_store = layout_store or JsonLayoutStore(self.storage_file)
        app = QApplication.instance()
        app.focusChanged.connect(self._focus_changed)
        app.installEventFilter(self)

    def register_tool_window(self, spec: ToolWindowSpec):
        """注册元信息，不立即调用工厂；重复 id 直接报错，避免覆盖已有控件。"""
        if spec.id in self.specs:
            raise ValueError(f"工具窗口标识重复：{spec.id}")
        if spec.shortcut:
            self._check_shortcut(spec.shortcut)
        self.specs[spec.id] = spec
        peers = [state for state in self.states.values() if state.position == spec.position]
        self.states[spec.id] = ToolState(spec.id, spec.position, mode=spec.mode, available=spec.available, order=len(peers), last_position=spec.position)
        if spec.shortcut:
            self._add_action("tool:" + spec.id, spec.title, spec.shortcut, lambda: self.toggle(spec.id))
        pending = self._pending_tool_states.pop(spec.id, None)
        if pending is not None:
            self.states[spec.id] = ToolState(**pending)
            self.states[spec.id].available = spec.available
            if self.states[spec.id].host_id not in self.hosts:
                self.states[spec.id].host_id = "main"
            if self.hosts:
                self.refresh()
        self.tool_registered.emit(spec.id)
        return self.states[spec.id]

    def panel(self, tool_id):
        """取得持久面板实例；首次调用触发工厂，后续调用不重新构造业务控件。"""
        self._require_tool(tool_id)
        if tool_id not in self.panels:
            try:
                self.panels[tool_id] = ToolPanel(self, self.specs[tool_id])
            except Exception as error:
                self.tool_failed.emit(tool_id, str(error))
                raise
        return self.panels[tool_id]

    def unregister_tool_window(self, tool_id, *, keep_layout=True, dispose=True):
        """卸载工具并清理动作和外壳；可保留返回位置供应用稍后重新注册。

        默认销毁内容；dispose=False 时将隐藏、无父对象的内容返回给调用方接管。
        先解除所有容器归属，再删除包装控件，避免 Qt 连带销毁已交还的内容。
        """
        self._require_tool(tool_id)
        state = self.states[tool_id]
        if keep_layout:
            self._pending_tool_states[tool_id] = asdict(state)
        else:
            self._pending_tool_states.pop(tool_id, None)
            # 永久卸载同时清理内建模板，防止恢复默认布局时重新保留该工具的状态。
            if self._default_snapshot:
                snapshot = self._default_snapshot
                snapshot["tools"] = [item for item in snapshot["tools"] if item["id"] != tool_id]
        panel = self.panels.pop(tool_id, None)
        content = None
        if panel:
            panel.hide()
            if not dispose:
                content = panel.content
                content.hide()
                content.setParent(None)
            panel.setParent(None)
            panel.deleteLater()
        action = self.actions.pop("tool:" + tool_id, None)
        if action:
            for widget in action.associatedObjects():
                if isinstance(widget, QWidget):
                    widget.removeAction(action)
            action.deleteLater()
        del self.specs[tool_id], self.states[tool_id]
        self._suspended_tools.discard(tool_id)
        if self.active_id == tool_id:
            self.active_id = ""
        # 临时展开容器也属于工具注册生命周期；先移除再刷新，防止延迟布局回调
        # 用已经注销的标识访问 states。内容已在上方交还或安排销毁，不会重复释放。
        for host in self.hosts.values():
            overlay = host.overlays.pop(tool_id, None)
            if overlay is not None:
                overlay.hide()
                overlay.deleteLater()
        self.refresh()
        self.tool_unregistered.emit(tool_id)
        return content

    def _check_shortcut(self, shortcut, excluding=""):
        sequence = QKeySequence(shortcut)
        if sequence.isEmpty():
            raise ValueError("快捷键无效")
        if any(key != excluding and sequence in action.shortcuts() for key, action in self.actions.items()):
            raise ValueError(f"快捷键已被占用：{shortcut}")

    def register_action(self, action_id, title, callback, *, shortcut="", icon=""):
        """注册业务动作；按钮、菜单和快捷键可以复用返回的同一个 QAction。"""
        if not action_id or action_id in self.actions:
            raise ValueError("动作标识为空或重复")
        action = self._add_action(action_id, title, shortcut, callback)
        if icon:
            action.setIcon(self.theme.icon(icon))
            action.setProperty("desktop_icon", icon)
        return action

    def set_shortcut(self, action_id, shortcut):
        """修改或清空快捷键；冲突在变更前拒绝，不影响原来的按键绑定。"""
        if shortcut:
            self._check_shortcut(shortcut, excluding=action_id)
        self.actions[action_id].setShortcut(QKeySequence(shortcut))
        if action_id.startswith("tool:"):
            self.specs[action_id[5:]].shortcut = shortcut

    def unregister_action(self, action_id):
        """释放宿主注册的动作及其快捷键；停靠框架内建动作不能通过此接口移除。"""
        if action_id.startswith("tool:"):
            raise ValueError("工具动作应随工具窗口注销")
        action = self.actions.pop(action_id, None)
        if action is not None:
            for widget in action.associatedObjects():
                if isinstance(widget, QWidget):
                    widget.removeAction(action)
            action.deleteLater()

    def _require_tool(self, tool_id):
        if tool_id not in self.states:
            raise KeyError(f"未知工具窗口：{tool_id}")

    def _add_action(self, key, title, shortcut, callback):
        if key in self.actions:
            return self.actions[key]
        action = QAction(title, self)
        if shortcut:
            self._check_shortcut(shortcut)
            action.setShortcut(QKeySequence(shortcut))
            action.setShortcutContext(self.shortcut_context)
        action.triggered.connect(callback)
        self.actions[key] = action
        for host in self.hosts.values():
            host.addAction(action)
        return action

    def install_window_actions(self, host):
        """给唯一主宿主关联动作；仅保留默认恢复、区域尺寸和内容页切换快捷键。"""
        definitions = [
            ("default", "恢复默认布局", "Shift+F12", self.restore_default_layout),
            ("resize_left", "向左拉伸", "Ctrl+Alt+Shift+Left", lambda: self.resize_active(-36, 0)),
            ("resize_right", "向右拉伸", "Ctrl+Alt+Shift+Right", lambda: self.resize_active(36, 0)),
            ("resize_up", "向上拉伸", "Ctrl+Alt+Shift+Up", lambda: self.resize_active(0, -36)),
            ("resize_down", "向下拉伸", "Ctrl+Alt+Shift+Down", lambda: self.resize_active(0, 36)),
            ("previous_view", "上一个内容页", "Alt+Left", lambda: self.cycle_content(-1)),
            ("next_view", "下一个内容页", "Alt+Right", lambda: self.cycle_content(1)),
        ]
        for key, title, shortcut, callback in definitions:
            self._add_action(key, title, shortcut, callback)
        for action in self.actions.values():
            host.addAction(action)

    def activate(self, tool_id, focus=True):
        """显示并激活工具窗；同一停靠格仅有一个占位面板，覆盖窗可以叠在其上。"""
        self._require_tool(tool_id)
        state = self.states[tool_id]
        if not self.is_tool_available(tool_id):
            return False
        # 先验证并构造内容，再改变任何布局状态。工厂抛出异常时原布局和活动项保持不变。
        self.panel(tool_id)
        if state.host_id not in self.hosts:
            state.host_id = "main"
        for other in self.states.values():
            if other.id == tool_id or not other.visible or not self.is_tool_available(other.id):
                continue
            if other.mode in (ViewMode.DOCK_UNPINNED, ViewMode.UNDOCK):
                other.visible = False
            if state.position != "editor" and state.mode in (ViewMode.DOCK_PINNED, ViewMode.DOCK_UNPINNED) and other.host_id == state.host_id and other.position == state.position and other.mode in (ViewMode.DOCK_PINNED, ViewMode.DOCK_UNPINNED):
                other.visible = False
        state.visible = True
        self.specs[tool_id].notification = False
        self.mark_active(tool_id)
        self.refresh()
        if focus:
            self._focus_panel(tool_id)
        return True

    def _focus_panel(self, tool_id):
        panel = self.panel(tool_id)
        window = self.hosts["main"].window()
        if window.isMinimized():
            window.showNormal()
        window.raise_()
        window.activateWindow()
        content = panel.content.currentWidget() if isinstance(panel.content, QTabWidget) else panel.content
        content.setFocus(Qt.FocusReason.OtherFocusReason)

    def mark_active(self, tool_id):
        """仅更新活动标识和标题显隐，不迁移控件，适用于鼠标按下与焦点事件。"""
        if tool_id not in self.states:
            return
        changed = self.active_id != tool_id
        self.active_id = tool_id
        for panel in self.panels.values():
            panel.update_header()
        if changed:
            self.active_changed.emit(tool_id)

    def toggle(self, tool_id):
        """按面板的显隐状态切换：已显示时隐藏，隐藏时激活并取得焦点。

        侧栏按钮与工具快捷键共用此接口；是否关闭只取决于 visible，不依赖
        active_id。启动、恢复布局或返回画布后，面板仍可显示但没有焦点，
        此时首次切换也应直接关闭。不可用或临时暂停的工具保持原状态。
        """
        if not self.is_tool_available(tool_id):
            return
        state = self.states[tool_id]
        if state.visible:
            self.hide(tool_id)
        else:
            self.activate(tool_id)

    def hide(self, tool_id):
        """隐藏指定工具面板，保留模式、内容实例和主窗口内返回位置。

        tool_id 为已注册的工具标识，未知标识在变更前抛出 KeyError；返回 None。
        隐藏活动面板后返回最后使用的文档；隐藏非活动面板时，若原焦点控件在
        布局刷新后仍有效、可见且可用，则恢复其输入焦点，避免重挂其他面板时
        打断用户操作。本方法须在 Qt 主线程调用，不销毁业务控件或改变其所有权。
        """
        self._require_tool(tool_id)
        was_active = self.active_id == tool_id
        previous_focus = QApplication.focusWidget()
        self.states[tool_id].visible = False
        if was_active:
            self.active_id = ""
        self.refresh()
        # 隐藏活动面板后还给最后使用的文档，不提供额外导航动作或快捷键。
        if was_active:
            self._focus_editor()
        elif (previous_focus is not None and isValid(previous_focus)
              and previous_focus.isVisible() and previous_focus.isEnabled()
              and QApplication.focusWidget() is not previous_focus):
            # refresh 会暂存并重挂所有面板；只恢复仍留在布局中的原焦点控件。
            previous_focus.setFocus(Qt.FocusReason.OtherFocusReason)

    def set_available(self, tool_id, available):
        """控制应用式工具的可用性；不可用时移除栏入口，且不继续占据停靠位置。"""
        self._require_tool(tool_id)
        self.states[tool_id].available = bool(available)
        if not available:
            self.states[tool_id].visible = False
            if self.active_id == tool_id:
                self.active_id = ""
        self.refresh()

    def is_tool_available(self, tool_id):
        """查询工具当前是否可交互，同时考虑注册可用性与临时业务上下文。"""
        self._require_tool(tool_id)
        return self.states[tool_id].available and tool_id not in self._suspended_tools

    def set_tools_suspended(self, tool_ids, suspended):
        """批量暂停或恢复工具，保留其显隐、位置、模式及尺寸等布局偏好。

        无文档等临时状态可暂停相关工具；暂停期间不显示面板，也不接受侧栏、菜单
        或快捷键激活。恢复后按原布局呈现。此状态不进入快照，恢复布局也不会解除
        暂停；所有标识验证成功后才更新，未知工具不会造成部分修改。
        """
        tool_ids = tuple(tool_ids)
        for tool_id in tool_ids:
            self._require_tool(tool_id)
        updated = self._suspended_tools.union(tool_ids) if suspended else self._suspended_tools.difference(tool_ids)
        if updated == self._suspended_tools:
            return
        self._suspended_tools = updated
        for tool_id in tool_ids:
            if action := self.actions.get("tool:" + tool_id):
                action.setEnabled(self.is_tool_available(tool_id))
        self.refresh()

    def move(self, tool_id, target: DockTarget):
        """原子移动：所有目标验证成功后才更改状态和 QWidget 所属容器。"""
        self._require_tool(tool_id)
        if target.host_id not in self.hosts:
            raise ValueError(f"目标框架不存在：{target.host_id}")
        if self.is_tool_available(tool_id):
            self.panel(tool_id)
        state = self.states[tool_id]
        if state.position != "editor":
            state.last_position = state.position
        peers = sorted((s for s in self.states.values() if s.id != tool_id and s.host_id == target.host_id and s.position == target.position), key=lambda s: s.order)
        index = len(peers) if target.index < 0 else min(target.index, len(peers))
        peers.insert(index, state)
        for order, peer in enumerate(peers):
            peer.order = order
        state.host_id = target.host_id
        state.position = str(target.position)
        state.editor_group = target.group_id
        if target.position == "editor":
            group = self.hosts[target.host_id].editor.group(target.group_id)
            state.editor_group = group.group_id
            token = "tool:" + tool_id
            order = [group.tabBar().tabData(n) for n in range(group.count()) if group.tabBar().tabData(n) != token]
            order.insert(len(order) if target.index < 0 else min(target.index, len(order)), token)
            group._desired_order = order
        if target.position != "editor":
            state.last_position = str(target.position)
        state.mode = ViewMode.DOCK_PINNED
        state.visible = False
        self.activate(tool_id)

    def set_view_mode(self, tool_id, mode: ViewMode):
        """转换三种主窗口内模式；编辑器内工具先回到最后停靠位置，隐藏工具保持隐藏。"""
        self._require_tool(tool_id)
        mode = ViewMode(mode)
        state = self.states[tool_id]
        if state.position == "editor":
            state.position = state.last_position
        state.mode = mode
        if state.visible:
            state.visible = False
            self.activate(tool_id)
        else:
            self.refresh()

    def set_option(self, key, value):
        """设置已定义的布尔布局选项，并同步主窗口；未知键在变更前拒绝。"""
        if key not in {field.name for field in fields(LayoutSettings)}:
            raise KeyError(f"未知布局选项：{key}")
        setattr(self.settings, key, bool(value))
        if key == "compact":
            self.theme = self.theme.with_options(compact=self.settings.compact)
        self.refresh()
        self.theme_changed.emit(self.theme.name)

    def set_theme(self, name):
        """原地刷新局部主题，保留业务输入焦点、光标和未提交草稿。"""
        self.theme = name.with_options(compact=self.settings.compact) if isinstance(name, Theme) else self.theme.with_options(name=name, compact=self.settings.compact)
        # 主题切换不改变内容归属，不能走拆卸/重挂面板的布局刷新路径。
        # 否则真实输入框会收到 FocusOut，把业务的防抖草稿意外提交。
        for host in self.hosts.values():
            host.refresh_theme()
        for panel in self.panels.values():
            panel.refresh_theme()
        for action in self.actions.values():
            if icon := action.property("desktop_icon"):
                action.setIcon(self.theme.icon(icon))
        self.theme_changed.emit(self.theme.name)
        self.schedule_save()

    def _detach_panels(self):
        # 迁移前统一暂存面板，保持业务控件实例及输入内容。
        for panel in self.panels.values():
            panel.hide()
            panel.setParent(self.parking)
        for host in self.hosts.values():
            host.clear_panels()

    @contextmanager
    def defer_layout_refresh(self):
        """在 Qt 主线程合并同一轮状态更新触发的布局刷新。

        作用域内状态照常更新，控件挂载、停靠冲突处理和布局通知推迟到退出时。
        允许嵌套，有刷新请求时由最外层在退出前统一刷新一次。适用于文档切换时
        多个应用各自暂停或恢复面板，避免过渡状态中的同格冲突改写展开偏好。
        """
        self._layout_refresh_depth += 1
        try:
            yield
        finally:
            self._layout_refresh_depth -= 1
            if self._layout_refresh_depth == 0 and self._layout_refresh_pending:
                self._layout_refresh_pending = False
                self.refresh()

    def refresh(self):
        """批量提交状态到 Qt 容器；迁移期间屏蔽焦点回调，完成后只发一次布局信号。"""
        if self.refreshing or self.closing:
            return
        if self._layout_refresh_depth:
            self._layout_refresh_pending = True
            return
        self.refreshing = True
        try:
            # 旧配置合并时可能出现同一格多个可见占位窗，统一消解。
            slots = {}
            for state in self.states.values():
                if state.visible and self.is_tool_available(state.id) and state.position != "editor" and state.mode in (ViewMode.DOCK_PINNED, ViewMode.DOCK_UNPINNED):
                    key = (state.host_id, state.position)
                    old = slots.get(key)
                    if old:
                        if old.id == self.active_id:
                            state.visible = False
                            continue
                        old.visible = False
                    slots[key] = state
            selection = {}
            orders = {}
            for host in self.hosts.values():
                for group in host.editor.groups:
                    selection[(host.host_id, group.group_id)] = group.tabBar().tabData(group.currentIndex()) if group.currentIndex() >= 0 else ""
                    orders[(host.host_id, group.group_id)] = [group.tabBar().tabData(n) for n in range(group.count())]
            self._detach_panels()
            for tool_id in self.specs:
                if action := self.actions.get("tool:" + tool_id):
                    action.setEnabled(self.is_tool_available(tool_id))
            for action in self.actions.values():
                if name := action.property("desktop_icon"):
                    action.setIcon(self.theme.icon(name))
            for host in list(self.hosts.values()):
                host.refresh()
                for group in host.editor.groups:
                    order = getattr(group, "_desired_order", None)
                    if order is not None:
                        group._desired_order = None
                    else:
                        order = orders.get((host.host_id, group.group_id), [])
                    present = [group.tabBar().tabData(n) for n in range(group.count())]
                    order = [token for token in order if token in present]
                    for desired, token in enumerate(order):
                        current = next(n for n in range(group.count()) if group.tabBar().tabData(n) == token)
                        if current != desired:
                            group.tabBar().moveTab(current, desired)
                    token = getattr(group, "_desired_selection", None)
                    if token is not None:
                        group._desired_selection = None
                    else:
                        token = selection.get((host.host_id, group.group_id), "")
                        active = self.states.get(self.active_id)
                        if active and active.visible and active.host_id == host.host_id and active.position == "editor" and host.editor.group(active.editor_group) is group:
                            token = "tool:" + active.id
                    if token:
                        for index in range(group.count()):
                            if group.tabBar().tabData(index) == token:
                                group.setCurrentIndex(index)
                                break
                # 工具全部重挂并恢复选中项后，才能区分临时空组与真正失去标签的分屏。
                host.editor._prune_empty_groups()
        finally:
            self.refreshing = False
        self.layout_changed.emit()
        self.schedule_save()

    def _focus_changed(self, old, new):
        if self.closing or self.refreshing or self._dragging:
            return
        # 菜单/下拉框会暂时改变 Qt 焦点；等同一事件循环完成后依据真实归属判断。
        # 宿主销毁后，Qt 会取消绑定到该宿主的焦点回调。
        host = self.hosts.get("main")
        if host is not None and isValid(host):
            QTimer.singleShot(0, host, self._process_focus)

    def _process_focus(self):
        if self.closing or self.refreshing or self._dragging or not isValid(self):
            return
        app = QApplication.instance()
        if app.activePopupWidget() is not None:
            return
        focus = app.focusWidget()
        if focus is None:
            return
        for document_id, doc in self.documents.items():
            page = doc["widget"]
            if not doc["closed"] and isValid(page) and (focus is page or page.isAncestorOf(focus)):
                for host in self.hosts.values():
                    location = host.editor.find_token(document_id)
                    if location and location[0].area.host is host:
                        self._last_editor[host.host_id] = document_id
                        self._set_active_document(document_id)
                        break
                break
        owner_id = ""
        widget = focus
        while widget:
            if isinstance(widget, ToolPanel) and widget.manager is self:
                owner_id = widget.tool_id
                break
            widget = widget.parentWidget()
        changed = False
        for state in self.states.values():
            if not state.visible or state.id == owner_id or not self.is_tool_available(state.id):
                continue
            if state.mode == ViewMode.DOCK_UNPINNED:
                state.visible = False
                changed = True
            elif state.mode == ViewMode.UNDOCK and owner_id:
                state.visible = False
                changed = True
        if owner_id:
            self.mark_active(owner_id)
        elif focus:
            was_active = bool(self.active_id)
            self.active_id = ""
            for panel in self.panels.values():
                panel.update_header()
            # 焦点回到编辑器或工具入口时也通知侧栏重绘，及时撤销活动蓝底。
            # 只同步外观，不通过 refresh 重挂业务控件，避免打断编辑器输入。
            if was_active:
                self.active_changed.emit("")
        if changed:
            self.refresh()

    def eventFilter(self, watched, event):
        if self.closing:
            return False
        if event.type() == QEvent.Type.MouseButtonPress and not self._dragging:
            widget = watched if isinstance(watched, QWidget) else None
            while widget:
                if isinstance(widget, ToolPanel) and widget.manager is self:
                    self.mark_active(widget.tool_id)
                    break
                widget = widget.parentWidget()
        return False

    def _focus_editor(self):
        """隐藏面板后返回主窗口最后获得焦点的文档，保留光标；不把编辑器内工具标签当作文档。"""
        if self._dragging:
            return
        host = self.hosts.get("main")
        if host:
            document_id = self._last_editor.get(host.host_id)
            location = host.editor.find_token(document_id) if document_id else None
            if not location or location[0].area.host is not host:
                location = None
                for group in host.editor.groups:
                    indexes = [group.currentIndex()] + list(range(group.count()))
                    for index in indexes:
                        if index >= 0 and group.tabBar().tabData(index) in self.documents:
                            location = (group, index)
                            break
                    if location:
                        break
            host.window().raise_()
            host.window().activateWindow()
            if location:
                group, index = location
                group.setCurrentIndex(index)
                group.widget(index).setFocus(Qt.FocusReason.ShortcutFocusReason)
            else:
                host.editor.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.active_id = ""
        for panel in self.panels.values():
            panel.update_header()

    def resize_active(self, dx, dy):
        if self.active_id not in self.states:
            return
        state = self.states[self.active_id]
        host = self.hosts[state.host_id]
        if state.mode == ViewMode.UNDOCK:
            region = state.position.split("_")[0]
            change = -dy if region == "bottom" else -dx if region == "right" else dx
            if change:
                overlay = host.overlays.get(state.id)
                current = host.region_sizes["overlay"][region]
                if overlay is not None and overlay.isVisible():
                    current = overlay.height() if region == "bottom" else overlay.width()
                host._set_region_extent(state.position, current + change, overlay=True)
        elif state.position != "editor":
            region = state.position.split("_")[0]
            change = -dy if region == "bottom" else -dx if region == "right" else dx
            if change:
                widget = getattr(host, region)
                current = widget.height() if region == "bottom" else widget.width()
                center = host.vertical.widget(0) if region == "bottom" else host.horizontal.widget(1)
                room = center.height() - 140 if region == "bottom" else center.width() - 220
                host._set_region_extent(state.position, current + min(change, max(0, room)))
        self.schedule_save()

    def cycle_content(self, direction):
        if self.active_id in self.panels:
            self.panels[self.active_id].cycle_view(direction)

    def tool_menu(self, tool_id, parent=None):
        state = self.states[tool_id]
        menu = QMenu(parent or self.hosts[state.host_id])
        menu.addAction("隐藏", lambda: self.hide(tool_id))
        modes = menu.addMenu("视图模式")
        mode_group = QActionGroup(modes)
        mode_group.setExclusive(True)
        for mode in ViewMode:
            action = modes.addAction(MODE_LABELS[mode])
            action.setCheckable(True)
            action.setChecked(state.mode == mode and state.position != "editor")
            mode_group.addAction(action)
            action.triggered.connect(lambda checked=False, selected=mode: self.set_view_mode(tool_id, selected))
        positions = menu.addMenu("移至")
        for position in DockPosition:
            action = positions.addAction(POSITION_LABELS[position])
            action.triggered.connect(lambda checked=False, selected=position: self.move(tool_id, DockTarget(selected, state.host_id)))
        positions.addSeparator()
        positions.addAction("编辑器标签", lambda: self.move(tool_id, DockTarget("editor", state.host_id)))
        menu.addSeparator()
        grouped = menu.addAction("分组标签")
        grouped.setCheckable(True)
        grouped.setChecked(state.grouped_tabs)
        grouped.setEnabled(isinstance(self.panel(tool_id).content, QTabWidget))
        grouped.triggered.connect(lambda checked: self.set_grouped_tabs(tool_id, checked))
        return menu

    def set_grouped_tabs(self, tool_id, grouped):
        """切换内容页的标签/下拉呈现；页面对象与当前页面不会因此重新创建。"""
        self.states[tool_id].grouped_tabs = bool(grouped)
        self.panel(tool_id).update_header()
        self.schedule_save()

    def encode_drag(self, kind, item_id):
        mime = QMimeData()
        mime.setData(MIME_TYPE, json.dumps({"session": self.session_token, "kind": kind, "id": item_id}).encode())
        return mime

    def decode_drag(self, mime):
        if not mime.hasFormat(MIME_TYPE):
            return None
        try:
            data = json.loads(bytes(mime.data(MIME_TYPE)))
            if data.get("session") != self.session_token:
                return None
            if data.get("kind") == "tool" and data.get("id") in self.states:
                return data
            if data.get("kind") == "document" and data.get("id") in self.documents:
                return data
        except (ValueError, TypeError, AttributeError):
            return None
        return None

    def start_tool_drag(self, tool_id, source, hotspot):
        self._start_drag("tool", tool_id, source, hotspot)

    def start_document_drag(self, token, source, hotspot):
        if token.startswith("tool:"):
            self._start_drag("tool", token[5:], source, hotspot)
        else:
            self._start_drag("document", token, source, hotspot)

    def _start_drag(self, kind, item_id, source, hotspot):
        if self._dragging:
            return
        self._dragging = True
        drag = QDrag(source)
        drag.setMimeData(self.encode_drag(kind, item_id))
        drag.setPixmap(source.grab())
        drag.setHotSpot(hotspot)
        try:
            # 只有主窗口内合法落点才提交移动；拖出窗口或按 Escape 均保持原状。
            # 不再把 IgnoreAction 解释成创建浮窗或辅助工作区的请求。
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            self._dragging = False
            for host in self.hosts.values():
                host.preview.hide()
                # Windows 原生拖放取消时不一定补发 dragLeaveEvent；统一释放两侧临时落点。
                host.left_rail.reset_drag()
                host.right_rail.reset_drag()
            drag.deleteLater()

    def add_document(self, document_id, title, widget, host_id="main", icon="document", *,
                     can_close=None, on_closed=None, modified=False, dispose_on_close=False,
                     on_duplicate=None, on_open_directory=None, group_id="", index=-1):
        """注册已有文档控件并显示；标识必须唯一，文档内容不进入布局配置。

        on_duplicate 可选，签名为无参回调并返回是否成功；提供后显示标签复制
        入口，回调负责新控件、标识及位置，原控件仍由本管理器持有。关闭决策及
        释放规则沿用 can_close、on_closed、dispose_on_close，仅限 GUI 线程。
        on_open_directory 为可选的无参布尔回调，提供后显示打开目录入口；宿主在
        调用时解析自己的最新文件路径。回调不会触发标签激活，也不进入布局配置。
        group_id 指定已有分屏，省略时沿用默认组。index 为组内插入位置，-1 表示追加。
        """
        if document_id in self.documents or not document_id or document_id.startswith("tool:"):
            raise ValueError(f"文档标识重复：{document_id}")
        if host_id not in self.hosts or not isinstance(widget, QWidget):
            raise ValueError("文档内容或目标宿主无效")
        if on_duplicate is not None and not callable(on_duplicate):
            raise TypeError("文档复制回调必须可调用或为 None")
        if on_open_directory is not None and not callable(on_open_directory):
            raise TypeError("打开所在文件夹回调必须可调用或为 None")
        self.documents[document_id] = {"title": title, "widget": widget, "icon": icon,
                                       "tooltip": "",
                                       "can_close": can_close, "on_closed": on_closed,
                                       "on_duplicate": on_duplicate,
                                       "on_open_directory": on_open_directory,
                                       "dispose_on_close": bool(dispose_on_close),
                                       "modified": bool(modified), "closed": False, "host_id": host_id}
        self.move_document(document_id, host_id, group_id, index)
        self.set_document_modified(document_id, modified)

    def register_document(self, spec: DocumentSpec, host_id="main", *, group_id="", index=-1):
        """在 GUI 线程按规格建立并登记控件，返回已交给导图桌面管理的 QWidget。

        group_id 指定已存在的编辑组，省略时使用默认组。index 从零开始，-1 追加。
        标识重复或窗口无效时先拒绝，工厂抛出异常时不产生文档登记。
        """
        if spec.id in self.documents or host_id not in self.hosts:
            raise ValueError("文档重复或宿主不存在")
        widget = spec.factory()
        self.add_document(spec.id, spec.title, widget, host_id, spec.icon,
                          can_close=spec.can_close, on_closed=spec.on_closed, modified=spec.modified,
                          dispose_on_close=spec.dispose_on_close, on_duplicate=spec.on_duplicate,
                          on_open_directory=spec.on_open_directory, group_id=group_id, index=index)
        return widget

    def duplicate_document(self, document_id: str) -> bool:
        """调用指定标签的业务复制回调，返回是否成功创建新视图。

        不依赖活动标签，也不自行复制内容或移动原标签；插入位置、输入检查及
        新文档注册由回调负责。未注册、已关闭或未提供回调时返回 False；回调
        异常通过 message 报告并返回 False。仅限 GUI 线程，不持久化回调。
        """
        document = self.documents.get(document_id)
        if document is None or document["closed"] or document.get("on_duplicate") is None:
            return False
        try:
            return bool(document["on_duplicate"]())
        except Exception as error:
            self.message.emit(f"复制标签失败：{error}")
            return False

    def open_document_directory(self, document_id: str) -> bool:
        """调用指定标签的目录打开回调，返回系统是否接受了打开请求。

        document_id 使用稳定标签标识；不依赖或改变活动文档，不提交输入、不保存
        文件。未注册、已关闭或未提供回调时返回 False；回调异常通过 message
        报告并返回 False。路径、日志及系统桌面服务由宿主负责，仅限 GUI 线程。
        """
        document = self.documents.get(document_id)
        if document is None or document["closed"] or document.get("on_open_directory") is None:
            return False
        try:
            return bool(document["on_open_directory"]())
        except Exception as error:
            self.message.emit(f"打开所在文件夹失败：{error}")
            return False

    def set_document_title(self, document_id: str, title: str) -> None:
        """更新已注册文档的显示标题，并保留修改标记和控件实例。

        document_id 不存在时抛出 KeyError；title 必须是非空字符串，否则抛出
        ValueError。关闭后保留的文档也能改名，重新打开时使用新标题。该方法
        只更新元信息，不修改业务数据、文档归属或布局中的稳定标识。
        """
        if not isinstance(title, str) or not title.strip():
            raise ValueError("文档标题不能为空")
        doc = self.documents[document_id]
        if doc["title"] == title:
            return
        doc["title"] = title
        self.set_document_modified(document_id, doc["modified"])
        location = self.hosts[doc["host_id"]].editor.find_token(document_id)
        if location:
            location[0].set_close_label(location[1], title)

    def set_document_tooltip(self, document_id: str, text: str) -> None:
        """为已登记文档保留完整提示，在移动和恢复分屏时随标签重新应用。"""
        doc = self.documents[document_id]
        if doc["tooltip"] != text:
            doc["tooltip"] = text
            location = self.hosts[doc["host_id"]].editor.find_token(document_id)
            if location:
                location[0].setTabToolTip(location[1], text)

    def set_document_actions(self, document_id: str, actions: Iterable[QAction]) -> None:
        """设置当前文档在标签栏右侧显示的图标动作，传入空序列可清除。

        document_id 必须已注册，否则抛出 KeyError；actions 按迭代顺序展示，
        含非 QAction 对象时抛出 TypeError，原有配置保持不变。动作由调用方
        持有和管理生命周期，必须在文档注销或清除这些入口前保持有效；框架
        不改变其父对象、不复制动作，也不另外配置快捷键。

        按钮直接跟随原动作的图标、提示和启用状态。每个编辑组仅展示当前
        文档的动作，切换标签、分屏、组内迁移、关闭后重开及布局恢复时
        自动同步；隐藏文档的配置仍然保留。此接口仅限 Qt GUI 线程调用，
        不修改文档内容、修改标记或布局快照，也不取得动作的所有权。
        """
        doc = self.documents[document_id]
        values = tuple(actions)
        if any(not isinstance(action, QAction) for action in values):
            raise TypeError("文档操作必须全部为 QAction")
        doc["header_actions"] = values
        for host in self.hosts.values():
            for group in host.editor.groups:
                if group.currentWidget() is doc["widget"]:
                    group._sync_document_actions()

    def set_document_modified(self, document_id, modified=True):
        """设置业务修改标记并更新所有框架中的标签；状态不包含文档实际内容。"""
        doc = self.documents[document_id]
        doc["modified"] = bool(modified)
        for host in self.hosts.values():
            location = host.editor.find_token(document_id)
            if location:
                group, index = location
                text = doc["title"] + (" *" if modified else "")
                if group.tabText(index) != text:
                    group.setTabText(index, text)

    def can_close_document(self, document_id):
        """业务关闭决策由回调负责；无决策的已修改文档默认拒绝关闭。"""
        doc = self.documents[document_id]
        callback = doc["can_close"]
        try:
            allowed = bool(callback()) if callback else not doc["modified"]
        except Exception as error:
            self.message.emit(f"文档关闭检查失败：{error}")
            return False
        if not allowed:
            self.message.emit(f"关闭已取消：{doc['title']}")
        return allowed

    def can_close_documents(self):
        """主窗口退出前检查所有仍打开的业务文档；任一拒绝即保留整个导图桌面。"""
        if self.close_guard is not None:
            return bool(self.close_guard([key for key, doc in self.documents.items() if not doc["closed"]]))
        return all(self.can_close_document(key) for key, doc in list(self.documents.items()) if not doc["closed"])

    def close_document(self, document_id, *, dispose=False):
        """按注册的关闭策略处理一份文档；显式 dispose=True 也可销毁缓存文档。"""
        return self.close_documents([document_id], dispose=dispose)

    def close_documents(self, document_ids, *, dispose=False):
        """先检查全部目标，全部允许后才移除标签；任一拒绝时不关闭任何目标。

        关闭过程中屏蔽容器临时选择通知，清理结束后统一选择剩余文档。业务可在
        can_close 中保存内容，在 on_closed 中停止计时器和订阅，控件销毁仍由本组件负责。
        关闭正在编辑的文档时优先继续编辑同一分屏的文档，工具面板焦点不随之切换。
        """
        ids = list(dict.fromkeys(document_ids))
        documents = [(key, self.documents[key]) for key in ids]
        allowed = (bool(self.close_guard(ids)) if self.close_guard is not None else
                   all(doc["closed"] or self.can_close_document(key) for key, doc in documents))
        if not allowed:
            return False
        focus = QApplication.focusWidget()
        group = None
        transfer_focus = False
        if self.active_document_id in ids:
            current = self.documents[self.active_document_id]
            location = self.hosts[current["host_id"]].editor.find_token(self.active_document_id)
            if location:
                group, index = location
                button = group.tabBar().tabButton(index, QTabBar.ButtonPosition.RightSide)
                page = current["widget"]
                transfer_focus = focus is not None and (
                    focus is page or page.isAncestorOf(focus) or focus is button)

        # 原活动文档释放和下一文档激活都可能改变停靠面板，仅挂载最终布局。
        with self.defer_layout_refresh():
            self._remove_documents(documents, dispose)
            self._select_remaining_document(group)
        # 在编辑权和面板都交接完毕后同步恢复焦点，下一次按键即可交给文档的焦点代理。
        if transfer_focus:
            remaining = self.documents.get(self.active_document_id)
            focus = remaining["widget"] if remaining else None
        if (focus is not None and isValid(focus) and focus.isVisible() and focus.isEnabled()
                and QApplication.focusWidget() is not focus):
            focus.setFocus(Qt.FocusReason.OtherFocusReason)
        self.schedule_save()
        return True

    def _remove_documents(self, documents, dispose):
        """移除已通过关闭检查的所有文档，并在业务控件暂存后收起空分屏。"""
        self._closing_documents = True
        try:
            for key, doc in documents:
                for host in self.hosts.values():
                    location = host.editor.find_token(key)
                    if location:
                        location[0].removeTab(location[1])
                        break
                doc["widget"].hide()
                doc["widget"].setParent(self.parking)
                first_close, doc["closed"] = not doc["closed"], True
                if first_close:
                    if doc["on_closed"]:
                        try:
                            doc["on_closed"]()
                        except Exception as error:
                            self.message.emit(f"文档关闭通知失败：{error}")
                    self.document_closed.emit(key)
                if dispose or doc["dispose_on_close"]:
                    self.documents.pop(key, None)
                    doc["widget"].deleteLater()
        finally:
            self._closing_documents = False
        # 所有关闭检查和业务控件暂存均已完成，再释放空分屏并选择剩余文档。
        for host in self.hosts.values():
            host.editor._prune_empty_groups()

    def _set_active_document(self, document_id):
        """记录逻辑活动文档，不移动页面或抢走侧栏输入焦点；空字符串表示没有文档。"""
        if self.refreshing or self._closing_documents:
            return
        if document_id and (document_id not in self.documents or self.documents[document_id]["closed"]):
            return
        if document_id:
            self._last_editor["main"] = document_id
        if self.active_document_id != document_id:
            self.active_document_id = document_id
            for host in self.hosts.values():
                for group in host.editor.groups:
                    group.tabBar().sync_group_activity()
            self.document_activated.emit(document_id)
            self.schedule_save()

    def _select_remaining_document(self, preferred_group=None):
        """保留有效活动页，否则优先选取原分屏的文档，再按编辑组顺序查找。"""
        current = self.documents.get(self.active_document_id)
        if current and not current["closed"]:
            return
        host = self.hosts.get("main")
        if host:
            for group in sorted(host.editor.groups, key=lambda item: item is not preferred_group):
                indexes = [group.currentIndex()] + list(range(group.count()))
                for index in indexes:
                    token = group.tabBar().tabData(index) if index >= 0 else None
                    if token in self.documents and not self.documents[token]["closed"]:
                        group.setCurrentIndex(index)
                        self._set_active_document(token)
                        return
        self._set_active_document("")

    def activate_document(self, document_id):
        """激活已打开的文档及其所在分组，保留原标签顺序、分屏和控件实例。"""
        for host in self.hosts.values():
            location = host.editor.find_token(document_id)
            if location and document_id in self.documents:
                group, index = location
                group.setCurrentIndex(index)
                self._set_active_document(document_id)
                group.widget(index).setFocus(Qt.FocusReason.OtherFocusReason)
                return
        raise ValueError("文档尚未打开")

    def open_document(self, document_id, host_id="main"):
        """重新打开已关闭的文档，继续使用同一内容实例和业务修改状态。"""
        self.move_document(document_id, host_id)

    def move_document(self, document_id, host_id, group_id="", index=-1):
        """将同一文档实例移到目标编辑组；index=-1 追加，未知框架或文档报错。"""
        if host_id not in self.hosts or document_id not in self.documents:
            raise ValueError("文档或目标框架不存在")
        doc = self.documents[document_id]
        doc["closed"] = False
        doc["host_id"] = host_id
        previous = self.refreshing
        self.refreshing = True
        try:
            # 移动时 removeTab 会临时激活源组的另一个文档。混合应用的活动通知
            # 可能暂停侧栏并触发布局刷新，提前回收尚未插入标签的目标空组。
            # 屏蔽中间焦点通知，直到标签真正进入目标容器后再公布唯一的最终活动项。
            self.hosts[host_id].editor.group(group_id).add_token(
                document_id, doc["widget"], doc["title"], self.theme.icon(doc["icon"], 16), index)
            self.set_document_modified(document_id, doc["modified"])
            self.hosts[host_id].editor._prune_empty_groups()
        finally:
            self.refreshing = previous
        self._set_active_document(document_id)
        self.schedule_save()

    def capture_layout(self):
        """生成纯数据快照，仅包含主窗口六区、编辑器完整标签顺序和面板状态。"""
        return {
            "schema_version": 1,
            "theme": self.theme.name,
            "settings": asdict(self.settings),
            "tools": [asdict(state) for state in self.states.values()] + [copy.deepcopy(item) for key, item in self._pending_tool_states.items() if key not in self.states],
            "active": self.active_id,
            "hosts": {host_id: {"sizes": copy.deepcopy(host._sizes),
                                "region_sizes": copy.deepcopy(host.region_sizes),
                                "editor": host.editor.snapshot(),
                                "current_group": self._current_editor_group(host),
                                "geometry": [host.window().x(), host.window().y(), host.window().width(), host.window().height()]}
                      for host_id, host in self.hosts.items()},
        }

    def _current_editor_group(self, host):
        """记录最后使用文档所在组，供旧多窗口会话合并选择稳定的标签接收位置。"""
        location = host.editor.find_token(self._last_editor.get("main", ""))
        if location:
            return location[0].group_id
        state = self.states.get(self.active_id)
        return state.editor_group if state and state.position == "editor" else host.editor.groups[0].group_id

    def set_default_layout(self):
        """由宿主在初始注册和排布完成后调用，独立保存内建默认快照。

        默认模板仅存在内存中，不从会话文件读取，也不随用户调整自动覆盖。
        """
        self._default_snapshot = copy.deepcopy(self.capture_layout())

    def restore_default_layout(self):
        """恢复宿主建立的默认模板；尚未建立模板时不改变当前状态。

        复用快照恢复的预检、迁移和延迟保存流程，模板自身不会被后续修改污染。
        """
        if self._default_snapshot is not None:
            self.restore_layout(self._default_snapshot)

    def restore_layout(self, layout: dict):
        """恢复版本化快照字典；不再接受布局名称，非法输入抛出 ValueError。

        深拷贝并完整预检后才迁移 QWidget，既不修改调用方快照，也避免无效数据
        破坏当前控件归属；恢复成功后继续通过会话自动保存记录当前排布。
        """
        data = copy.deepcopy(layout)
        self._validate_snapshot(data)
        data = self._normalize_snapshot(data)
        self._restore_snapshot(data)
        self.schedule_save()

    def _validate_snapshot(self, data):
        if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("tools"), list) or not isinstance(data.get("hosts"), dict) or "main" not in data["hosts"]:
            raise ValueError("不支持或损坏的布局格式")
        if data.get("theme") not in ("light", "dark"):
            raise ValueError("布局主题无效")
        if not isinstance(data.get("active", ""), str):
            raise ValueError("活动工具标识无效")
        if not isinstance(data.get("settings", {}), dict) or not all(isinstance(value, bool) for value in data.get("settings", {}).values()):
            raise ValueError("布局选项无效")
        if len(data["hosts"]) > 32 or len(data["tools"]) > 1000:
            raise ValueError("布局内容过大")
        seen = set()
        for item in data["tools"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item.get("id") in seen:
                raise ValueError("工具窗口状态无效或标识重复")
            seen.add(item.get("id"))
            if item.get("position") != "editor":
                DockPosition(item.get("position"))
            DockPosition(item.get("last_position", DockPosition.LEFT_TOP))
            # 仅持久化读取接受旧模式；公开接口继续通过 ViewMode 严格拒绝废弃值。
            if item.get("mode") not in {mode.value for mode in ViewMode} | {"float", "window"}:
                raise ValueError("工具窗口显示模式无效")
            if item.get("host_id") not in data["hosts"]:
                raise ValueError("布局引用不存在的框架")
            # 新快照不再保存面板几何；旧字段若存在仍先校验，避免坏数据部分恢复。
            geometry = item.get("geometry")
            if "geometry" in item and (not isinstance(geometry, list) or len(geometry) != 4 or not all(isinstance(value, int) and abs(value) <= 1000000 for value in geometry) or min(geometry[2:]) <= 0):
                raise ValueError("旧浮窗尺寸无效")
            if not isinstance(item.get("order"), int) or not isinstance(item.get("extent", 300), int):
                raise ValueError("窗口顺序或尺寸无效")
            if not all(isinstance(item.get(key, False), bool) for key in ("visible", "available", "grouped_tabs")) or not isinstance(item.get("editor_group", ""), str):
                raise ValueError("工具窗口的可见性或分组无效")
        def validate_editor(node, depth=0):
            if not isinstance(node, dict) or depth > 12:
                raise ValueError("编辑器分屏树无效")
            if node.get("kind") == "tabs":
                if not isinstance(node.get("tokens"), list) or not all(isinstance(token, str) for token in node["tokens"]):
                    raise ValueError("编辑器标签无效")
                if not isinstance(node.get("current", 0), int) or not isinstance(node.get("id"), str):
                    raise ValueError("编辑器当前页或标识无效")
            elif node.get("kind") == "split":
                if not isinstance(node.get("children"), list) or len(node["children"]) > 16:
                    raise ValueError("编辑器分屏过多")
                sizes = node.get("sizes", [])
                if not isinstance(sizes, list) or not all(isinstance(value, int) and 0 <= value <= 1000000 for value in sizes):
                    raise ValueError("编辑器比例无效")
                for child in node["children"]:
                    validate_editor(child, depth + 1)
            else:
                raise ValueError("编辑器容器类型无效")
        for host in data["hosts"].values():
            if not isinstance(host, dict):
                raise ValueError("框架状态无效")
            geometry = host.get("geometry", [0, 0, 1080, 760])
            if not isinstance(geometry, list) or len(geometry) != 4 or not all(isinstance(value, int) and abs(value) <= 1000000 for value in geometry) or min(geometry[2:]) <= 0:
                raise ValueError("框架几何无效")
            if not isinstance(host.get("sizes", {}), dict):
                raise ValueError("框架比例无效")
            for values in host.get("sizes", {}).values():
                if not isinstance(values, list) or not all(isinstance(value, int) and 0 <= value <= 1000000 for value in values):
                    raise ValueError("框架比例无效")
            region_sizes = host.get("region_sizes", {})
            if not isinstance(region_sizes, dict) or region_sizes.keys() - {"dock", "overlay"}:
                raise ValueError("区域尺寸类别无效")
            for values in region_sizes.values():
                if not isinstance(values, dict) or values.keys() - {"left", "right", "bottom"}:
                    raise ValueError("区域尺寸位置无效")
                if any(type(value) is not int or not 1 <= value <= 1000000 for value in values.values()):
                    raise ValueError("区域尺寸必须为有效的正整数")
            if "current_group" in host and not isinstance(host["current_group"], str):
                raise ValueError("编辑器当前组标识无效")
            validate_editor(host.get("editor"))

    def _normalize_snapshot(self, data):
        """将已预检的版本 1 快照迁移为区域尺寸模型，始终返回独立副本。

        新尺寸字段允许部分缺失。旧宿主的非零外部尺寸优先，工具尺寸仅用于一次性
        回填；活动、可见工具优先，同优先级沿用保存顺序。迁移不执行工厂或改变界面。
        """
        data = copy.deepcopy(data)

        def valid(value):
            return type(value) is int and 1 <= value <= 1000000

        for host_id, host in data["hosts"].items():
            region_sizes = default_region_sizes()
            peers = sorted((item for item in data["tools"] if item["host_id"] == host_id),
                           key=lambda item: (item["id"] != data.get("active"), not item.get("visible", False)))
            old_sizes = host.get("sizes", {})
            for region, splitter, index in [("left", "horizontal", 0), ("right", "horizontal", 2),
                                             ("bottom", "vertical", 1)]:
                old_values = old_sizes.get(splitter, [])
                previous = old_values[index] if index < len(old_values) else 0
                extent = next((item["extent"] for item in peers if valid(item.get("extent"))
                               and (item.get("last_position", "left_top") if item["position"] == "editor"
                                    else item["position"]).startswith(region + "_")), None)
                if valid(previous):
                    region_sizes["dock"][region] = previous
                elif extent is not None:
                    region_sizes["dock"][region] = extent
                if extent is not None:
                    region_sizes["overlay"][region] = extent
            for kind, values in host.get("region_sizes", {}).items():
                region_sizes[kind].update(values)
            host["region_sizes"] = region_sizes
        data.get("settings", {}).pop("remember_size", None)
        # 旧布局允许保留已移除的名称开关；迁移后不再应用或写回该字段。
        data.get("settings", {}).pop("show_names", None)
        self._merge_legacy_hosts(data)
        for item in data["tools"]:
            item.pop("extent", None)
            item.pop("geometry", None)
        return data

    def _merge_legacy_hosts(self, data):
        """将已校验的旧多宿主快照合并为单主窗口，不创建控件或修改运行时状态。

        保留主分屏树及各组当前标签；辅助宿主按文件顺序追加到主窗口记录的当前组。
        旧文件未记录当前组时，优先使用活动工具标签所属组，否则使用第一个标签组。
        所有标签全局去重，未注册工具也在纯数据层完成模式和归属迁移。
        """
        main = data["hosts"]["main"]

        def leaves(node):
            if node["kind"] == "tabs":
                yield node
            else:
                for child in node["children"]:
                    yield from leaves(child)

        groups = list(leaves(main["editor"]))
        if not groups:
            # 合法的空分屏树也必须有可接收标签的组；标识固定且只存在于本快照中。
            group = {"kind": "tabs", "id": "main-restored", "tokens": [], "current": 0}
            main["editor"] = group
            groups = [group]
        active = next((item for item in data["tools"] if item["id"] == data.get("active")
                       and item["host_id"] == "main" and item["position"] == "editor"), None)
        target_id = main.get("current_group", active.get("editor_group") if active else None)
        target = next((group for group in groups if group["id"] == target_id), groups[0])
        seen = set()
        locations = {}

        def append_tokens(group, tokens):
            for token in tokens:
                if token not in seen:
                    seen.add(token)
                    group["tokens"].append(token)
                    locations[token] = group["id"]

        # 去重后重新查找当前标签索引，避免前面的重复项移除导致选中项改变。
        for group in groups:
            tokens, current = group["tokens"], group.get("current", 0)
            selected = tokens[current] if 0 <= current < len(tokens) else None
            group["tokens"] = []
            append_tokens(group, tokens)
            group["current"] = group["tokens"].index(selected) if selected in group["tokens"] else 0
        for host_id, host in data["hosts"].items():
            if host_id != "main":
                for group in leaves(host["editor"]):
                    append_tokens(target, group["tokens"])

        migrated = []
        occupied = set()
        for item in data["tools"]:
            old_host, old_mode = item["host_id"], item["mode"]
            item["host_id"] = "main"
            if old_mode in ("float", "window"):
                item["mode"] = ViewMode.DOCK_PINNED.value
                if item["position"] != "editor":
                    item["position"] = item.get("last_position", item["position"])
            if item["position"] == "editor":
                token = "tool:" + item["id"]
                if token not in locations:
                    append_tokens(target, [token])
                item["editor_group"] = locations[token]
                group = next(group for group in groups if group["id"] == item["editor_group"])
                item["order"] = group["tokens"].index(token)
            elif item.get("visible") and item.get("available", True):
                if old_host != "main" or old_mode in ("float", "window"):
                    migrated.append(item)
                elif item["mode"] != ViewMode.UNDOCK:
                    occupied.add(item["position"])
        # 合并后同格不能同时显示多个停靠面板；优先原位置，再使用同边空位和其他空位。
        # 原主窗口的位置优先，避免辅助窗口面板挤走用户原本正在使用的面板。
        for item in migrated:
            if item["mode"] == ViewMode.UNDOCK:
                continue
            position = item["position"]
            candidates = sorted(DockPosition, key=lambda value: (value != position,
                                value.split("_")[0] != position.split("_")[0]))
            free = next((value.value for value in candidates if value not in occupied), None)
            if free is None:
                # 六个位置都已占用时追加为编辑器标签，不能通过隐藏来丢失原可见面板。
                token = "tool:" + item["id"]
                append_tokens(target, [token])
                item.update(position="editor", mode=ViewMode.DOCK_PINNED.value,
                            editor_group=target["id"], order=target["tokens"].index(token))
            else:
                item["position"] = item["last_position"] = free
                occupied.add(free)
        data["hosts"] = {"main": main}

    def _restore_snapshot(self, data):
        if self.preserve_open_documents:
            # 文件会话由业务维护：旧运行时标识不能重开文件，缺失于模板的现有文档
            # 则追加到接收组，避免恢复默认布局把仍在编辑的文件变成隐藏文档。
            data = copy.deepcopy(data)
            opened = [key for host in self.hosts.values() for group in host.editor.groups
                      for index in range(group.count())
                      if (key := group.tabBar().tabData(index)) in self.documents
                      and not self.documents[key]["closed"]]
            groups = []

            def collect(node):
                if node["kind"] == "tabs":
                    groups.append(node)
                    tokens = node["tokens"]
                    selected = tokens[node["current"]] if 0 <= node["current"] < len(tokens) else None
                    node["tokens"] = [token for token in tokens if token.startswith("tool:") or token in opened]
                    node["current"] = node["tokens"].index(selected) if selected in node["tokens"] else 0
                else:
                    for child in node["children"]:
                        collect(child)

            collect(data["hosts"]["main"]["editor"])
            if not groups:
                node = {"kind": "tabs", "id": uuid4().hex[:8], "tokens": [], "current": 0}
                data["hosts"]["main"]["editor"] = node
                groups.append(node)
            present = {token for group in groups for token in group["tokens"]}
            target = next((group for group in groups if group["id"] == data["hosts"]["main"].get("current_group")), groups[0])
            target["tokens"].extend(key for key in opened if key not in present)
            for group in groups:
                if self.active_document_id in group["tokens"]:
                    group["current"] = group["tokens"].index(self.active_document_id)
        # 恢复前先创建即将显示的已注册工具；业务工厂失败时尚未拆卸任何现有容器。
        for item in data["tools"]:
            if item["id"] in self.specs and item["id"] not in self._suspended_tools and item.get("visible") and item.get("available", True):
                self.panel(item["id"])
        self.refreshing = True
        try:
            self._detach_panels()
            for doc in self.documents.values():
                doc["widget"].hide()
                doc["widget"].setParent(self.parking)
            self.settings = LayoutSettings(**{key: bool(value) for key, value in data.get("settings", {}).items() if key in {field.name for field in fields(LayoutSettings)}})
            self.theme = self.theme.with_options(name=data["theme"], compact=self.settings.compact)
            for host_id, host_data in data["hosts"].items():
                host = self.hosts[host_id]
                host.region_sizes = copy.deepcopy(host_data["region_sizes"])
                sizes = host_data.get("sizes", {})
                for key, values in sizes.items():
                    if key in host._sizes and isinstance(values, list) and all(isinstance(v, int) and v >= 0 for v in values):
                        host._sizes[key] = values
                host.editor.restore_structure(host_data["editor"])
            valid_fields = {field.name for field in fields(ToolState)}
            self._pending_tool_states = {}
            for state in self.states.values():
                state.visible = False
                state.host_id = "main"
            for item in data["tools"]:
                if item["id"] in self.states:
                    self.states[item["id"]] = ToolState(**{key: value for key, value in item.items() if key in valid_fields})
                else:
                    self._pending_tool_states[item["id"]] = {key: value for key, value in item.items() if key in valid_fields}
            for host in self.hosts.values():
                host.editor.restore_documents()
            for document_id, doc in self.documents.items():
                doc["host_id"] = "main"
                doc["closed"] = not any(host.editor.find_token(document_id) for host in self.hosts.values())
                self.set_document_modified(document_id, doc["modified"])
            self.active_id = data.get("active", "") if data.get("active") in self.states else ""
        finally:
            self.refreshing = False
        self.refresh()
        if self.preserve_open_documents and self.active_document_id in self.documents:
            location = self.hosts["main"].editor.find_token(self.active_document_id)
            if location:
                location[0].setCurrentIndex(location[1])
        self._select_remaining_document()
        self.theme_changed.emit(self.theme.name)

    @contextmanager
    def defer_session_saving(self):
        """在 GUI 线程暂缓布局持久化，防止异步启动过程把半成品覆盖到旧配置。

        进入时停止已排队的防抖计时；作用域内仍可处理 Qt 事件、注册文档及恢复布局，
        但自动保存和显式 save_session 均不写入存储。不修改 refreshing，因此正常
        布局刷新、焦点通知及业务信号继续运行。允许嵌套，最外层正常退出后安排一次
        延迟保存，记录最终完整状态；异常退出不主动补写，内存布局不在此处回滚。
        宿主应把文件会话恢复及 load_session 放入同一作用域，不能在中途提前释放。
        """
        self._session_save_depth += 1
        self._save_timer.stop()
        completed = False
        try:
            yield
            completed = True
        finally:
            self._session_save_depth -= 1
            if completed and self._session_save_depth == 0:
                self.schedule_save()

    def schedule_save(self):
        if not self.closing and not self.refreshing and self._session_save_depth == 0:
            self._save_timer.start()

    def save_session(self, *, raise_errors=False):
        """仅保存当前会话快照；默认 JSON 存储采用原子替换。

        保留版本 1 的会话外层及快照格式，不再写入命名布局集合或当前布局名称。
        读取旧配置后的下一次正常保存也会自然清除这些废弃字段。
        启用窗口位置记忆时，主窗口记录随布局一起原子提交。
        定时保存遇到写入错误时通过 message 通知。显式退出可传 raise_errors=True，
        由窗口捕获错误并保留所有控件，供用户重试。
        """
        if self.closing or self._session_save_depth or not self.hosts:
            return
        payload = {"schema_version": 1, "session": self.capture_layout()}
        if self.remember_window_placement:
            payload["window_placement"] = capture_window_placement(self.hosts["main"].window())
        try:
            self.layout_store.save(payload)
        except (OSError, TypeError, ValueError) as error:
            if raise_errors:
                raise
            self.message.emit(f"布局未能保存：{error}")

    def load_session(self):
        """加载保存的会话并返回成功标记，损坏配置回到内建模板。

        独立桌面宿主启用窗口位置记忆时，应在首次显示前调用本方法。布局恢复
        成功后，再按当前显示器恢复主窗口位置及最大化或全屏状态。
        """
        try:
            payload = self.layout_store.load()
            if payload is None:
                return False
            if payload.get("schema_version") != 1:
                raise ValueError("不支持的会话版本")
            # 旧文件中的命名布局字段已经废弃；只校验实际会话，避免废弃数据损坏
            # 导致仍然有效的窗口排布、主题和尺寸无法恢复。
            self._validate_snapshot(payload["session"])
            layout = self._normalize_snapshot(payload["session"])
            self._restore_snapshot(layout)
            if self.remember_window_placement:
                restore_window_placement(
                    self.hosts["main"].window(), payload.get("window_placement"),
                    layout["hosts"]["main"].get("geometry"),
                )
            return True
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            if self._default_snapshot:
                self._restore_snapshot(copy.deepcopy(self._default_snapshot))
            self.message.emit(f"布局文件无效，已恢复默认布局：{error}")
            return False

    def shutdown(self):
        """应用退出前调用：先保存，再断开全局事件与计时器，最后释放隐藏内容。"""
        if self.closing:
            return
        self.save_session()
        self._stop_callbacks()

    @Slot()
    def _stop_callbacks(self):
        """在正常关闭或宿主直接销毁时停止处理全局事件及待保存请求。"""
        if self.closing:
            return
        self.closing = True
        self._save_timer.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
            app.focusChanged.disconnect(self._focus_changed)
        if isValid(self.parking):
            self.parking.deleteLater()
