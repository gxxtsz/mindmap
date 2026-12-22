"""页面路径控件与视图快照；所有导航均独立于内容事务和文件保存。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from math import isfinite
from typing import Literal

from mindmap_core import ChangeEvent, MindMapError, PathEntry, Theme
from mindmap_core.node_pages import GRAPH_PAGE_TYPE, parse_graph_page_id
from PySide6.QtCore import QPointF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QTransform
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QMenu, QMessageBox, QToolButton, QWidget

from mindmap_qt_editor.icons import toolbar_icon
from mindmap_qt_editor.theme import apply_ui_palette, dialog_styles, ui_colors

from .interactions import document_interaction
from .page_references import choose_reference_root
from .view import MIN_ZOOM


def _finite_number(value):
    """将 JSON 数字转成有限浮点数；布尔、超大整数和非数值返回 None，不抛出异常。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if isfinite(number) else None


class PathNavigation(QWidget):
    """显示页面路径和当前页操作的固定高度导航栏。

    返回和上级路径点击发送导航意图。Markdown 末项只标识当前文档，普通祖先仍可从右键菜单跳转。
    空间不足时将路径收起到菜单，每一级仍可跳转。
    收藏按钮在路径重排中复用，文档操作交给所属画布。
    """

    navigate_requested = Signal(object, object)
    back_requested = Signal()
    favorite_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("mindmap_path_navigation")
        self.setAccessibleName("导图路径导航")
        self.setFixedHeight(36)
        self.setMinimumWidth(0)
        self.entries, self.selection_count = [], 0
        self._full_entries: tuple[PathEntry, ...] = ()
        self.page_kinds = {}
        self._signature = None
        self._colors = None
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(8, 3, 8, 3)
        self.row.setSpacing(3)
        self.back_button = QToolButton(self)
        self.back_button.setToolTip("返回上级")
        self.back_button.setAccessibleName("返回上级")
        self.back_button.setFixedWidth(26)
        self.back_button.clicked.connect(self.back_requested)
        self.row.addWidget(self.back_button)
        # 星标独立于页面路径项，路径省略、主题切换和窗口重排均复用同一按钮。
        self.favorite_button = QToolButton(self)
        self.favorite_button.setObjectName("mindmap_page_favorite")
        self.favorite_button.setCheckable(True)
        self.favorite_button.setFixedSize(28, 28)
        self.favorite_button.setIconSize(QSize(16, 16))
        self.favorite_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.favorite_button.clicked.connect(self.favorite_requested)
        self.favorite_button.hide()
        self._favorite_visible = False
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._rebuild)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context_menu)

    @property
    def full_path(self):
        """完整页面路径不受省略布局影响，供提示、复制及无障碍描述使用。"""
        return " › ".join(entry.text for entry in self._full_entries)

    def set_path(self, entries, *, page_id=None, selection_count=0,
                 page_kinds: Mapping[str | None, str] | None = None, reference_return=False,
                 full_entries: tuple[PathEntry, ...] | None = None):
        """同步页面根路径、类型图标和选择数量，不修改引擎路径对象。

        entries 是参与布局和窄窗口折叠的路径项。full_entries 可额外保存普通祖先，
        用于悬停提示、右键跳转、复制和辅助说明，省略时与 entries 一致。
        Markdown 的完整路径保留所属节点与文档类型两项，可见末项只显示节点名，
        不接收焦点或触发导航。左侧返回按钮和各级上级入口仍由宿主处理。
        page_kinds 将页面 ID 映射到 main、submap、detail、inspiration、graph、markdown 或 extension。
        省略时兼容旧调用，None 使用主导图图标，其余使用子导图图标。
        类型变化会触发重建，不改变完整路径、复制内容或跳转目标。
        主导图通常不能返回；reference_return 为真时仍可回到发起引用的节点。
        宿主同步返回按钮的说明。仅在 GUI 线程调用，不提交内容或改变撤销历史。
        """
        entries = list(entries)
        if full_entries is None:
            full_entries = tuple(entries)
        kinds = {entry.page_id: (page_kinds or {}).get(
            entry.page_id, "main" if entry.page_id is None else "submap") for entry in full_entries}
        signature = (tuple(entries), full_entries, tuple(kinds.items()), page_id, selection_count, reference_return)
        if signature == self._signature:
            return
        self._signature = signature
        self._full_entries = full_entries
        self.entries, self.selection_count, self.page_kinds = entries, selection_count, kinds
        self.back_button.setEnabled(page_id is not None or reference_return)
        self.setToolTip(self.full_path)
        self.setAccessibleDescription(self.full_path)
        self._rebuild()

    def set_ui_colors(self, colors):
        """独立跟随外壳色板，保证深浅主题和菜单均可辨认，不修改导图主题。"""
        if colors == self._colors:
            return
        self._colors = colors
        apply_ui_palette(self, colors)
        self.back_button.setIcon(toolbar_icon("page_up", colors.muted, colors.border, colors.accent))
        self.back_button.setIconSize(QSize(16, 16))
        self.setStyleSheet(
            f"QWidget#mindmap_path_navigation {{background:{colors.field}; border-bottom:1px solid {colors.border};}}"
            f"QToolButton {{color:{colors.muted}; border:0; border-radius:4px; padding:3px 5px;}}"
            f"QToolButton:hover {{background:{colors.hover}; color:{colors.text};}}"
            f"QToolButton:disabled {{color:{colors.border};}}"
            f"QToolButton[last=true] {{color:{colors.accent}; font-weight:600;}}"
            f"QLabel {{color:{colors.muted}; background:transparent;}}" + dialog_styles(colors)
        )
        self._rebuild()

    def set_favorite_state(self, *, visible: bool, checked: bool, enabled: bool) -> None:
        """同步当前页星标，仅修改界面，不提交收藏或发送操作信号。

        visible 指示当前页是否为子导图；checked 表示已收藏；enabled 由宿主根据
        只读及编辑状态决定。调用返回 None，按钮在路径重排中保持同一实例；
        收藏请求通过 favorite_requested 交回宿主校验，不把标识写入显示文字。
        """
        changed = self._favorite_visible != visible
        self._favorite_visible = visible
        self.favorite_button.setChecked(checked)
        self.favorite_button.setEnabled(enabled)
        text = "取消收藏当前子导图" if checked else "收藏当前子导图"
        self.favorite_button.setToolTip(text)
        self.favorite_button.setAccessibleName(text)
        self._sync_favorite_icon()
        if changed:
            self._rebuild()

    def _sync_favorite_icon(self):
        colors = self._colors or ui_colors(Theme())
        checked = self.favorite_button.isChecked()
        self.favorite_button.setIcon(toolbar_icon(
            "favorite_on" if checked else "favorite", colors.accent if checked else colors.muted,
            colors.border, colors.accent))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_timer.start(0)

    def _menu(self):
        menu = QMenu(self)
        if self._colors:
            apply_ui_palette(menu, self._colors)
        return menu

    def _is_markdown_path(self) -> bool:
        """根据末项的页面类型识别文档页，避免用可改名的节点标题判断。"""
        return bool(self.entries) and self.page_kinds[self.entries[-1].page_id] == "markdown"

    def _add_path_actions(self, menu, entries):
        """让右键菜单和窄窗口菜单按路径顺序定位，重名节点使用各自的页面和节点标识。"""
        colors = self._colors or ui_colors(Theme())
        for entry in entries:
            action = menu.addAction(entry.text.replace("&", "&&"))
            kind = self.page_kinds[entry.page_id]
            action.setIcon(toolbar_icon(kind, colors.muted, colors.border, colors.accent))
            if kind == "markdown":
                # 极窄窗口会把当前文档一并收入菜单，仍然只作位置提示。
                action.setEnabled(False)
                continue
            action.triggered.connect(lambda checked=False, item=entry:
                                     self.navigate_requested.emit(item.page_id, item.node_id))

    def _context_menu(self, position):
        menu = self._menu()
        menu.addAction("复制完整路径", lambda: QApplication.clipboard().setText(self.full_path))
        if self._is_markdown_path() and len(self._full_entries) > 2:
            self._add_path_actions(menu.addMenu("转到上级节点"), self._full_entries[:-2])
        menu.exec(self.mapToGlobal(position))
        menu.deleteLater()

    def _rebuild(self):
        """按图标、文字及页内按钮宽度重排，空间不足时把路径项收进菜单。"""
        # 重排只改变本控件布局，不改变路径内容；清理旧控件可避免频繁选择造成堆积。
        while self.row.count() > 1:
            widget = self.row.takeAt(1).widget()
            if widget is not None and widget is not self.favorite_button:
                widget.hide()
                widget.deleteLater()
        self.favorite_button.setVisible(self._favorite_visible)
        self._sync_favorite_icon()
        if not self.entries:
            self.row.addStretch()
            return
        colors = self._colors or ui_colors(Theme())
        metrics = self.fontMetrics()
        # 预留 16 像素图标、4 像素间隔及原文字内边距；省略文字时同样扣除。
        icon_space = 20
        menu_width, separator_space, min_page_width = 30, 14, 32
        narrow_path_width = menu_width + separator_space + min_page_width
        widths = [min(180, metrics.horizontalAdvance(entry.text.replace("\n", " ")) + 14 + icon_space)
                  for entry in self.entries]
        available = self.width() - self.back_button.width() - 25 - (32 if self._favorite_visible else 0)
        badge_text = f"已选 {self.selection_count} 项"
        badge_width = metrics.horizontalAdvance(badge_text) + self.row.spacing()
        show_badge = self.selection_count > 1 and available - badge_width >= narrow_path_width
        if show_badge:
            available -= badge_width
        indices = list(range(len(self.entries)))
        hidden = []
        if len(indices) > 2 and sum(widths) + separator_space * (len(indices) - 1) > available:
            start, used = len(indices) - 1, widths[0] + widths[-1] + 55
            while start > 1 and used + widths[start - 1] + separator_space <= available:
                start -= 1
                used += widths[start] + separator_space
            hidden = list(range(1, start))
            indices = [0, None, *range(start, len(self.entries))]
        # 窄视图优先在菜单旁显示当前页，空间再缩小时将完整路径放入菜单。
        if len(indices) > 1 and available < 166:
            last = len(self.entries) - 1
            keep_last = available >= narrow_path_width
            hidden = list(range(last if keep_last else last + 1))
            indices = [None, last] if keep_last else [None]
        page_budget = available - separator_space * (len(indices) - 1) - (menu_width if hidden else 0)
        # 短标题只占实际宽度，剩余空间留给长标题，避免整行有空位时仍把文档名截断。
        visible_widths = sorted(widths[i] for i in indices if i is not None)
        page_width = min_page_width
        for offset, width in enumerate(visible_widths):
            page_width = max(min_page_width, page_budget // (len(visible_widths) - offset))
            if width >= page_width:
                break
            page_budget -= width
        for offset, index in enumerate(indices):
            if offset:
                separator = QLabel("›", self)
                self.row.addWidget(separator)
                separator.show()
            button = QToolButton(self)
            button.setAutoRaise(True)
            if index is None:
                button.setText("…")
                button.setAccessibleName("查看路径中的页面")
                button.setToolTip(self.full_path if len(indices) == 1 else "查看路径中的其他页面")
                menu = self._menu()
                self._add_path_actions(menu, (self.entries[i] for i in hidden))
                button.setMenu(menu)
                button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
                button.setFixedWidth(menu_width)
            else:
                entry = self.entries[index]
                width = min(widths[index], page_width)
                text = entry.text.replace("\n", " ")
                kind = self.page_kinds[entry.page_id]
                button.setProperty("page_kind", kind)
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                button.setIconSize(QSize(16, 16))
                color = colors.accent if index == len(self.entries) - 1 else colors.muted
                button.setIcon(toolbar_icon(kind, color, colors.border, colors.accent))
                label = metrics.elidedText(text, Qt.TextElideMode.ElideRight, width - 12 - icon_space)
                button.setText(label.replace("&", "&&"))
                button.setFixedWidth(width)
                button.setToolTip(self.full_path if kind == "markdown" else entry.text)
                button.setAccessibleName(entry.text)
                button.setProperty("last", index == len(self.entries) - 1)
                if kind == "markdown":
                    # 保留当前项的蓝色图标和文字。由路径栏接收悬停、右键，点击不抢编辑器焦点。
                    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    button.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                    button.setAccessibleDescription(self.full_path)
                else:
                    button.clicked.connect(lambda checked=False, item=entry:
                                           self.navigate_requested.emit(item.page_id, item.node_id))
            self.row.addWidget(button)
            button.show()
        self.row.addStretch()
        if show_badge:
            badge = QLabel(badge_text, self)
            self.row.addWidget(badge)
            badge.show()
        if self._favorite_visible:
            self.row.addWidget(self.favorite_button)
        self.row.activate()


@dataclass
class PageViewState:
    """当前会话的视图快照；focus_id 仅保存导航临时显示范围，不提供手动聚焦入口。

    快照只记录显示状态，不复制节点内容或改写折叠字段，也不进入文档撤销历史。
    """

    transform: QTransform
    center: QPointF
    selection: tuple[str, ...]
    focus_id: str | None


@dataclass(frozen=True)
class _ReferenceOrigin:
    """一次引用跳转的来源，只属于当前画布，不随文件或会话保存。"""

    page_id: str | None
    node_id: str
    inspiration_root_id: str | None


@dataclass(eq=False)
class _NavigationGuard:
    """保留原有布尔检查约定，每次注册独立持有本次检查的失败原因。"""

    check: Callable[[], bool]
    rejection_message: Callable[[], str | None] | None

    def __call__(self) -> bool:
        return self.check()


class PageNavigationMixin:
    """画布内部页面协调器；文件引擎始终保持同一个实例和统一历史。"""

    def _init_page_navigation(self, layout):
        self._current_page_id = None
        self._detail_origin = None
        self._reference_origin = None
        self._page_states = {}
        self._inspiration_root_id = None
        self._last_inspiration_root = None
        self._view_undo, self._view_redo = [], []
        self._inspiration_stay = False
        self._creating_inspiration = False
        self._navigation_guards = []
        self.path_navigation = PathNavigation(self)
        self.path_navigation.back_requested.connect(lambda: self.call(self.return_to_parent_page))
        self.path_navigation.navigate_requested.connect(
            lambda page, node: self.call(lambda: self.navigate_to(page, node)))
        self.path_navigation.favorite_requested.connect(self._toggle_current_page_favorite)
        layout.addWidget(self.path_navigation)

    def _toggle_current_page_favorite(self):
        # 可选中按钮会先切换外观，输入法检查可能拒绝操作；无论成功或失败都以
        # 正式文档重新同步星标，避免候选期间显示尚未真正保存的收藏状态。
        self.call(lambda: self.set_submap_favorite(
            self.current_page_id, not self.engine.is_submap_favorite(self.current_page_id)))
        self._sync_navigation()

    @property
    def current_page_id(self):
        """当前显示区域标识，None 为主导图；其余为附属页或灵感区，不改变文档。"""
        return self._current_page_id

    @property
    def current_page_kind(self):
        """查询活动页面类别，菜单可据此隐藏详情页内禁止使用的两类创建入口。"""
        return self._document.kind

    @property
    def current_inspiration_root_id(self) -> str | None:
        """返回当前想法画布的游离根；空态及其他页面返回 None。

        标识仅描述显示范围，不代表新增页面，也不改变节点真实区域归属。
        仅在 GUI 线程、画布存活时读取；附属页返回时由导航重新解析其所属想法。
        """
        return self._inspiration_root_id if self.current_page_kind == "inspiration" else None

    def _view_key(self):
        if self.current_page_id == self.engine.inspiration_id:
            return (self.current_page_id, self._inspiration_root_id)
        return self.current_page_id

    def _inspiration_root_for(self, node_id):
        """沿普通父链解析游离根；附属页面由页面导航负责，不跨入口猜测归属。"""
        if node_id not in self._book_document.nodes or self.engine.node_page_id(node_id) != self.engine.inspiration_id:
            return None
        while (parent := self.engine.parent_id(node_id)) is not None:
            node_id = parent
        return node_id

    def _local_page_owner(self, document_id: str) -> str | None:
        """把文档入口 ID 转成当前画布的选择 ID。入口不在当前页时返回 None。

        图节点按所属图和局部标识校验，树页直接使用文档标识。仅在 GUI 线程读取
        当前读模型，避免不同页恰好有同名或同局部 ID 的节点时误选。
        """
        if self.graph is None:
            return document_id if document_id in self._document.nodes else None
        location = self.engine.graph_node_location(document_id)
        if location is not None and location[0] == parse_graph_page_id(self.current_page_id):
            return location[1] if location[1] in self._document.nodes else None
        return None

    def _page_owner_id(self, key: str, *, require_selection=False) -> str:
        """把树节点或图内局部节点解析为拥有页面的文档 ID。

        菜单修改传入 require_selection 以复查图节点仍是单选。图标可明确传入局部
        ID，不要求该节点已选中。无效目标抛出 MindMapError。
        """
        if self.graph is None:
            return key
        if require_selection and (self.selection_count != 1 or not self.is_node_selected(key)):
            raise MindMapError("请先选择一个图节点")
        document_id = self.engine.graph_node_document_id(self._graph_target()[1], key)
        if document_id is None:
            raise MindMapError("此图节点没有附属页面")
        return document_id

    def _attached_page_owner(self, page_id: str | None) -> str | None:
        """查询页面的直接入口文档 ID。主导图和灵感区没有入口。"""
        if page_id in (None, self.engine.inspiration_id):
            return None
        owner = parse_graph_page_id(page_id)
        return owner if owner is not None else self._book_document.page_record(page_id).owner_id

    def _choose_inspiration_root(self, preferred=None, old_order=()):
        roots = self._book_document.inspiration.root_ids
        root = self._inspiration_root_for(preferred)
        if root in roots:
            return root
        if preferred in old_order and roots:
            return roots[min(old_order.index(preferred), len(roots) - 1)]
        return self._last_inspiration_root if self._last_inspiration_root in roots else next(iter(roots), None)

    def capture_page_view_state(self) -> dict[str, object]:
        """返回当前页的独立 JSON 兼容快照，供宿主保存工作现场。

        无参数；返回值包含 page_id（None 为主导图）、zoom、场景中心 center、
        按树顺序排列的 selection，以及导航临时显示范围 focus_id。嵌套列表均为
        新对象，调用方可以序列化或修改，不会影响画布缓存；不包含其他已访问页、
        文档内容、输入草稿或 Qt 对象，也不提交编辑、不改变历史或修改标记。

        尚未完成首次定位时使用目标视图，隐藏标签使用隐藏前的逻辑中心，不记录
        占位视口。只能在 GUI 线程且画布存活时调用；dispose 后抛出 MindMapError。
        快照由调用方拥有，画布释放后仍可读取，但只应用于对应文件重新加载后的画布。
        """
        if self._disposed:
            raise MindMapError("画布已释放，不能读取页面视图")
        self._cache_page_view()
        state = self._page_states[self._view_key()]
        return {
            "page_id": self._current_page_id,
            "zoom": state.transform.m11(),
            "center": [state.center.x(), state.center.y()],
            "selection": list(state.selection),
            "focus_id": state.focus_id,
        }

    def restore_page_view_state(self, state: Mapping[str, object]) -> None:
        """在文件加载后恢复当前页面及视图，返回 None，不修改文档或创建历史记录。

        state 为 capture_page_view_state 返回的映射或从本机 JSON 解码的同形数据。
        页面按稳定 ID 匹配；不存在的页面回退主导图默认视图。无效倍率或中心只
        重置目标页视图，有限正倍率限制在 10%～400%；选择只保留属于当前页的
        可见有效节点，空选择保持为空，非空选择全部失效时回退页根。focus_id
        仅恢复有效的导航临时范围，不改写折叠字段，也不会恢复编辑器或输入草稿。

        本接口供初始化使用，允许只读画布。参数不是映射、画布已释放、正文仍在
        编辑或导航检查发现输入法候选时抛出 MindMapError，原状态保持不变；不
        请求提交面板草稿。宿主应先结束输入再调用，或在安装新画布前恢复。
        仅限 GUI 线程；不持有传入映射或其中的可变列表。定位复用画布拥有的
        单次定时器，等待实际显示与布局，隐藏、替换文档或释放不会留下悬空回调。
        """
        if self._disposed:
            raise MindMapError("画布已释放，不能恢复页面视图")
        if not isinstance(state, Mapping):
            raise MindMapError("页面视图快照必须是对象")
        if self.editor is not None or self.is_composing or not all(
                guard() for guard in tuple(self._navigation_guards)):
            raise MindMapError("请先结束编辑和输入法候选，再恢复页面视图")
        page_id = state.get("page_id")
        page_exists = (page_id is None or isinstance(page_id, str)) and self._book_document.has_page(page_id)
        if not page_exists:
            page_id = None
        root = state.get("inspiration_root_id")
        root = root if isinstance(root, str) else None
        if page_id == self.engine.inspiration_id:
            root = self._choose_inspiration_root(root)
        key = (page_id, root) if page_id == self.engine.inspiration_id else page_id
        zoom = _finite_number(state.get("zoom"))
        center = state.get("center")
        coordinates = ([_finite_number(value) for value in center]
                       if isinstance(center, (list, tuple)) and len(center) == 2 else [None, None])
        valid_view = page_exists and zoom is not None and zoom > 0 and None not in coordinates
        if valid_view:
            document = self._book_document.page_view(
                page_id, inspiration_root_id=root if page_id == self.engine.inspiration_id else None)
            selection = state.get("selection")
            ids = (tuple(dict.fromkeys(key for key in selection if isinstance(key, str) and key in document.nodes))
                   if isinstance(selection, (list, tuple)) else ())
            empty_selection = isinstance(selection, (list, tuple)) and not selection
            focus = state.get("focus_id")
            focus = focus if isinstance(focus, str) and focus in document.nodes else None
            if not ids and not empty_selection:
                ids, focus = (document.root_id,), None
            center = QPointF(*coordinates)
            zoom = min(4.0, max(MIN_ZOOM, zoom))
            self._page_states[key] = PageViewState(
                QTransform.fromScale(zoom, zoom), center, ids, focus)
        else:
            # 不让同一实例先前访问过的缓存覆盖损坏记录应使用的默认视图。
            self._page_states.pop(key, None)
        self._switch_page(page_id, cache=False, inspiration_root_id=root)
        if valid_view:
            if ids and not self.selection_count:
                # 文件可能被外部重新折叠；不强行展开或留下不可见的非空选择。
                self.focus_id = None
                self.refresh()
                self.select_nodes([self._document.root_id])
            self._view_restore_center = QPointF(center)
            self._view_reset_pending = True
            if not self.view.isVisible():
                self.view._hidden_center = QPointF(center)
            self._schedule_view_reset()

    def register_navigation_guard(
        self, callback: Callable[[], bool], *, rejection_message: Callable[[], str | None] | None = None,
    ) -> Callable[[], None]:
        """注册切页前的同步输入检查，返回只解除本次注册的函数。

        callback 返回 False 时保留原页。此时才调用可选的 rejection_message
        读取本次失败原因，不应再次提交草稿。未提供或返回空值时沿用候选输入提示。
        """
        guard = _NavigationGuard(callback, rejection_message)
        self._navigation_guards.append(guard)

        def remove():
            if guard in self._navigation_guards:
                self._navigation_guards.remove(guard)

        return remove

    def _prepare_page_navigation(self, composing_message: str = "请先完成输入法候选，再切换导图页面"):
        """检查输入法候选并提交有效的面板与正文草稿，供切页和节点操作共用。"""
        if self.is_composing:
            raise MindMapError(composing_message)
        for guard in tuple(self._navigation_guards):
            if not guard():
                reason = guard.rejection_message() if guard.rejection_message else None
                raise MindMapError(reason or composing_message)
        self.edits_flush_requested.emit()
        self.finish_edit(commit=True)

    def _cache_page_view(self):
        # 首次居中尚未执行时先完成请求，防止快速进入再返回恢复到初始化占位视口。
        if self._view_reset_pending and self.view.isVisible():
            self._apply_view_reset()
        transform = QTransform(self.view.transform())
        center = self._view_restore_center
        if center is None:
            center = self.view._hidden_center
        if self._view_reset_pending and self._view_restore_center is None:
            # 隐藏的新文件尚未获得真实视口，保存其目标根中心和 100%，不能把旧
            # 文件的变换或隐藏控件的占位中心带入正常退出记录。
            rect = (self.layout_result.bounds if self.graph is not None
                    else self.layout_result.nodes.get(self.focus_id or self._document.root_id))
            center = QPointF(rect.x + rect.width / 2, rect.y + rect.height / 2) if rect else QPointF()
            transform = QTransform()
        if center is None:
            center = self.view.mapToScene(self.view.viewport().rect()).boundingRect().center()
        self._page_states[self._view_key()] = PageViewState(
            transform, QPointF(center), tuple(self.selected_node_ids()), self.focus_id)

    def _switch_page(
        self, page_id, *, notify=True, cache=True, inspiration_root_id=None, detail_origin=None,
        reference_origin=None,
    ):
        """切换页内读模型及视图；可记录详情入口或引用来源作为临时返回位置。

        来源仅属于当前画布，不进入文件或会话快照；其他导航清除旧来源，避免
        再次从不同入口进入同一详情时返回错误页面。撤销删除仍由调用方选择有效祖先。
        """
        if not self._book_document.has_page(page_id):
            raise MindMapError("导图页面不存在")
        self._stop_svg_drop()
        event = ChangeEvent("切换导图页面", (), self.engine.revision, "navigation")
        if notify:
            self.document_changing.emit(event)
        self.view.cancel_interaction()
        if cache:
            self._cache_page_view()
        old_page = self.current_page_id
        self.view.graph_edge_edit.clear_selection()
        self._cancel_branch_menu()
        self._view_reset_timer.stop()
        self._view_reset_pending = False
        self._view_restore_center = None
        # 恢复缩放时，Qt 的 setTransform 会同步触发 scrollContentsBy，进而刷新视口图元。
        # 此刻即将换成新页节点，旧页布局和测量缓存还未替换，不能继续按旧布局取节点。
        # 先停用旧页的视口同步；refresh 会用新页的布局重新确定是否启用虚拟化并重建图元。
        self._virtualized = False
        self._current_page_id = page_id
        kind = self._book_document.page_kind(page_id)
        self._detail_origin = detail_origin if kind == "detail" else None
        self._reference_origin = reference_origin
        if page_id != old_page:
            self._graph_layout_cache = None
        if page_id == self.engine.inspiration_id:
            self._inspiration_root_id = self._choose_inspiration_root(
                inspiration_root_id or self._inspiration_root_id)
            if self._inspiration_root_id:
                self._last_inspiration_root = self._inspiration_root_id
        self._document = self._book_document.page_view(
            page_id, inspiration_root_id=self._inspiration_root_id if kind == "inspiration" else None)
        self._page_chain = [page_id] if kind == "inspiration" else [entry.page_id for entry in self._page_path_entries()]
        self._node_parents = self._document.parents()
        self._invalidate_selection_order()
        self._incremental_layout = None
        self._visual_document = None
        self._measure_dirty = None
        state = self._page_states.get(self._view_key())
        self.focus_id = state.focus_id if state and state.focus_id in self._document.nodes else None
        self.view.setTransform(state.transform if state else QTransform())
        self.refresh()
        ids = [key for key in state.selection if key in self._document.nodes] if state else []
        self.select_nodes(ids if state and not state.selection else ids or [self._document.root_id])
        if state:
            self.view.update_navigation_rect(center=state.center)
        else:
            self.reset_view()
        if not self.view.isVisible():
            self.view._hidden_center = (QPointF(state.center) if state else
                                       self.view.mapToScene(self.view.viewport().rect()).boundingRect().center())
        self._sync_navigation()
        self._update_actions()
        if notify:
            self.document_changed.emit(event)
        self.page_changed.emit(page_id)
        if page_id == self.engine.inspiration_id and (notify or old_page != page_id):
            self.inspiration_sidebar_requested.emit()

    def navigate_to(self, page_id: str | None, node_id: str | None = None) -> None:
        """按页面和节点标识导航，先检查输入法候选并提交有效草稿。

        树页恢复现场后定位指定节点。折叠目标通过临时显示范围定位，不改写折叠状态。
        图页路径项的 node_id 是拥有该图的文档节点 ID，省略时只打开并恢复视图。点击当前
        图页路径项会传入该标识，有内容时将整图居中，保留倍率、节点选择和连线选择。
        只读也可导航。导航本身不生成内容历史，仅在画布所属 GUI 线程调用。
        """
        self._prepare_page_navigation()
        owner = parse_graph_page_id(page_id)
        if owner is not None:
            if node_id not in (None, owner):
                raise MindMapError("路径节点与目标图页不一致")
            if page_id != self.current_page_id:
                self._enter_graph_page(owner)
            elif node_id == owner and self.graph is not None and self.graph.nodes:
                self.center_root()
            return
        if node_id is not None and self.engine.node_page_id(node_id) != page_id:
            raise MindMapError("路径节点与目标页面不一致")
        if page_id == self.engine.inspiration_id:
            root = self._choose_inspiration_root(node_id or self._last_inspiration_root)
            if page_id != self._current_page_id or self._inspiration_root_id != root:
                self._switch_page(page_id, inspiration_root_id=root)
            else:
                self.inspiration_sidebar_requested.emit()
        elif page_id != self._current_page_id:
            self._switch_page(page_id)
        if node_id is not None:
            self._locate_page_node(node_id)

    def _locate_page_node(self, node_id):
        """在已通过导航检查的当前页定位有效节点，不再次提交草稿或检查候选。

        折叠及临时范围外的目标只临时显示，不修改普通后代的折叠状态。转换操作
        已在提交前完成输入检查，提交后复用此处定位，避免第二次检查把已成功的
        转换报告为失败；调用方必须保证节点确实属于当前页。
        """
        if self.graph is not None and node_id not in self.layout_result.nodes:
            raise MindMapError("图节点已删除")
        if node_id not in self.layout_result.nodes:
            self.focus_id = None
            self.refresh()
        if node_id not in self.layout_result.nodes:
            self.focus_id = node_id
            self.refresh()
        # 先完成目标页的初始定位，防止延迟回到页根覆盖本次滚动。
        if self._view_reset_pending:
            self._apply_view_reset()
        self.select_nodes([node_id])
        self.view.ensureVisible(self.node_items[node_id].sceneBoundingRect(), 35, 35)

    def enter_submap(self, node_id=None):
        """进入入口拥有的子导图，恢复该页视图。

        图页参数为局部 ID，树页参数为文档 ID。成功后记住当前入口的选择；只读可
        导航，输入法候选期间保留当前页。
        """
        key = node_id or self.current_node_id()
        document_id = self._page_owner_id(key)
        node = self.engine.get_node(document_id)
        if not node.submap_id:
            raise MindMapError("此节点没有子导图")
        self._prepare_page_navigation()
        node = self.engine.get_node(document_id)
        if not node.submap_id:
            raise MindMapError("此节点没有子导图")
        self.select_nodes([key])
        self._switch_page(node.submap_id)

    def _reference_selection(self):
        """返回唯一可设引用的选中节点；根和纯图片仍可使用其他原有操作。"""
        selected = self.selected_node_ids()
        if len(selected) != 1 or selected[0] in self._document.root_ids:
            return None
        node = self._document.nodes.get(selected[0])
        return node if node is not None and not node.is_image_node else None

    def _page_reference_choices(self):
        """按当前文件枚举实际的单根页面，路径用于搜索，根 ID 用于确认。"""
        book = self._book_document
        choices = []
        for page_id, root_id, label in (
            (None, book.root_id, "主导图"),
            *((page.id, page.root_id, "子导图") for page in book.submaps.values()),
            *((page.id, page.root_id, "详情页") for page in book.detail_pages.values()),
        ):
            if page_id != self.current_page_id:
                path = " › ".join(" ".join(entry.text.split()) or "（空主题）"
                                  for entry in self.engine.node_path(root_id))
                choices.append((root_id, label, path))
        return choices

    @document_interaction
    def choose_page_reference(self) -> None:
        """为单选普通节点设置或更换引用；取消时不产生引用变更或历史记录。

        沿用切页的草稿和输入法检查。对话框开启期间允许自动保存或无关编辑；关闭
        后若文档、页面、选中节点或引用本身改变，要求重新选择，避免覆盖其他视图的编辑。
        """
        self._ensure_editable()
        node = self._reference_selection()
        if node is None:
            raise MindMapError("请选择一个普通文字节点来引用页面")
        key = node.id
        view_key, generation = self._view_key(), self.engine.document_generation
        self._prepare_page_navigation()
        node = self._reference_selection()
        if (self._disposed or node is None or node.id != key or view_key != self._view_key()
                or generation != self.engine.document_generation):
            raise MindMapError("导图或所选节点已变化，请重新设置引用")
        previous = node.page_reference_root_id
        root_id = choose_reference_root(self, self._page_reference_choices(), current_root_id=previous,
                                        colors=self._ui_colors)
        if root_id is None:
            return
        self._ensure_editable()
        node = self._reference_selection()
        if (self._disposed or node is None or node.id != key or node.page_reference_root_id != previous
                or view_key != self._view_key() or generation != self.engine.document_generation):
            raise MindMapError("导图或所选节点已变化，请重新设置引用")
        self.engine.set_page_reference(key, root_id)

    @document_interaction
    def clear_page_reference(self) -> None:
        """解除单选节点的引用，保留原文；只读、输入法候选或选择失效时不修改。"""
        self._ensure_editable()
        node = self._reference_selection()
        if node is None or node.page_reference_root_id is None:
            raise MindMapError("请选择一个引用了页面的节点")
        view_key, generation = self._view_key(), self.engine.document_generation
        self._prepare_page_navigation()
        self._ensure_editable()
        current = self._reference_selection()
        if (self._disposed or current is None or current.id != node.id
                or current.page_reference_root_id != node.page_reference_root_id
                or view_key != self._view_key() or generation != self.engine.document_generation):
            raise MindMapError("导图或所选节点已变化，请重新解除引用")
        self.engine.set_page_reference(node.id, None)

    def open_page_reference(self, node_id: str | None = None) -> None:
        """在当前标签定位引用目标页的根；只读也可用，来源现场只在本画布缓存。

        node_id 省略时使用当前节点，明确传入时必须属于当前视图。输入法、目标失效
        或提交侧栏草稿后入口发生变化时抛出 MindMapError，不执行跳转。
        """
        key = self.current_node_id() if node_id is None else node_id
        if key not in self._document.nodes:
            raise MindMapError("引用节点不在当前页面")
        target = self.engine.resolve_page_reference(key)
        if target is None:
            raise MindMapError("此节点没有页面引用")
        view_key, generation = self._view_key(), self.engine.document_generation
        self._prepare_page_navigation()
        if (self._disposed or view_key != self._view_key() or generation != self.engine.document_generation
                or key not in self._document.nodes
                or self._document.nodes[key].page_reference_root_id != target.node_id):
            raise MindMapError("页面引用已变化，请重新跳转")
        origin = _ReferenceOrigin(self.current_page_id, key, self.current_inspiration_root_id)
        self.select_nodes([key])
        self._switch_page(target.page_id, reference_origin=origin)
        self._locate_page_node(target.node_id)

    @document_interaction
    def create_submap(self):
        """为当前普通叶子或单选图节点创建并进入子导图，返回新页面 ID。

        无参数；纯图片、只读或输入法候选会抛出 MindMapError，纯图片检查先于
        草稿提交。创建属于内容历史，进入属于临时导航；只在 GUI 线程、画布
        存活时调用，页面及图元由所属文档和画布管理。图节点的现有连线保留。
        """
        return self._create_owned_tree_page("submap")

    def _create_owned_tree_page(self, kind: Literal["detail", "submap"]) -> str:
        """在当前树节点或单选图节点上创建附页，输入检查后提交并切换本视图。"""
        self._ensure_editable()
        if not self.engine.can_create_node_pages(self.current_page_id):
            raise MindMapError("详情页内及其中的旧图不能创建详情页、子导图或图")
        key = self.current_node_id()
        target = self._graph_target() if self.graph is not None else None
        if target is not None:
            if self.selection_count != 1:
                raise MindMapError("请先选择一个图节点")
        elif self.engine.get_node(key).is_image_node:
            raise MindMapError("纯图片节点不能拥有详情页或子导图")
        self._prepare_page_navigation()
        origin = (self.current_page_id, self.current_inspiration_root_id, key) if kind == "detail" else None
        if target is not None:
            self._read_active_graph(target)
            page_id = self.engine.create_graph_node_page(target[1], key, kind=kind)
        else:
            create = self.engine.create_detail_page if kind == "detail" else self.engine.create_submap
            page_id = create(key)
        self._switch_page(page_id, detail_origin=origin)
        return page_id

    @document_interaction
    def convert_descendants_to_submap(self) -> str:
        """把当前单选节点的后代转为子导图并进入，返回新页面 ID。

        无参数；只读、多选、非法节点及输入法候选抛出中文 MindMapError。
        结构条件先于草稿提交检查，正式提交时由引擎再次校验结构，防止草稿提交
        改变结构后继续使用旧实体。转换只记一条内容历史，进入属于临时导航；
        必须在 GUI 线程及画布存活期间调用，页面及节点仍由文档持有。
        """
        self._ensure_editable()
        if self.selection_count != 1:
            raise MindMapError("请选择一个有普通后代的节点")
        key = self.current_node_id()
        node = self.engine.get_node(key)
        if self.current_page_kind == "detail" or node.is_image_node:
            raise MindMapError("纯图片节点及详情页内节点不能转换为子导图")
        if not node.children or node.submap_id:
            raise MindMapError("请选择有普通后代且尚无子导图的节点")
        self._prepare_page_navigation()
        page_id = self.engine.convert_descendants_to_submap(key)
        self._switch_page(page_id)
        return page_id

    @document_interaction
    def convert_submap_to_descendants(self) -> None:
        """将当前单选入口的子导图接回后代，返回 None，并定位展开后的入口。

        无参数；只读、多选、无子导图或输入法候选时抛出 MindMapError。
        草稿和正文沿用切页前检查，根节点独立内容的保留由引擎统一决定。
        仅转换当前一层，恢复入口所在页的视口后保证入口可见；操作及来源标识
        只属于当前画布，不强制其他共享视图跟随导航。仅在 GUI 线程调用。
        """
        self._ensure_editable()
        if self.selection_count != 1:
            raise MindMapError("请选择一个拥有子导图的入口节点")
        key = self.current_node_id()
        if not self.engine.get_node(key).submap_id:
            raise MindMapError("此节点没有子导图")
        self._prepare_page_navigation()
        self.engine.convert_submap_to_descendants(key)
        self._locate_page_node(key)

    @document_interaction
    def set_submap_favorite(self, page_id: str, favorite: bool) -> None:
        """通过画布修改指定子导图收藏，返回 None，不切换当前页面或强制定位。

        page_id 必须指向当前文件的子导图，favorite 必须为布尔值。只读、无效目标
        或尚未完成的输入法候选抛出 MindMapError，文档及草稿保持原状。实际修改前
        请求面板提交有效草稿并完成正文编辑；重复状态直接返回，避免无意义提交。
        界面应通过 call() 调用本接口，把错误交给统一错误信号；历史和保存由引擎负责。
        """
        if not self.editable:
            raise MindMapError("只读模式不能修改子导图收藏")
        if not isinstance(page_id, str) or page_id not in self._book_document.submaps:
            raise MindMapError("只能收藏当前文件中有效的子导图")
        if not isinstance(favorite, bool):
            raise MindMapError("子导图收藏状态必须为布尔值")
        if self.engine.is_submap_favorite(page_id) == favorite:
            return
        if self.is_composing or not all(guard() for guard in tuple(self._navigation_guards)):
            raise MindMapError("请先完成输入法候选，再修改子导图收藏")
        self.edits_flush_requested.emit()
        self.finish_edit(commit=True)
        self.engine.set_submap_favorite(page_id, favorite)

    def toggle_submap_favorite(self, node_id: str | None = None) -> None:
        """切换入口节点拥有的子导图收藏，省略 node_id 时使用当前节点。

        该接口供节点右键动作使用，目标与当前显示页面的星标相互独立。节点没有
        子导图或标识无效时抛出 MindMapError；只读及输入检查复用 set_submap_favorite。
        调用返回 None，不创建页面、不导航，成功后由文档事件同步全部收藏入口。
        """
        node = self.engine.get_node(self._page_owner_id(
            node_id or self.current_node_id(), require_selection=node_id is None))
        if not node.submap_id:
            raise MindMapError("此节点没有子导图")
        self.set_submap_favorite(node.submap_id, not self.engine.is_submap_favorite(node.submap_id))

    def enter_detail_page(self, node_id=None):
        """查看共享详情，返回时恢复发起页面；只读同样允许导航。

        node_id 省略时使用当前选择；图页使用局部 ID，树页使用文档 ID。
        详情可归属其他页，返回时使用发起页及入口；目标不存在时抛出 MindMapError。
        仅切换当前画布的临时导航，不改变详情归属、文档、历史或保存标记。
        """
        key = node_id or self.current_node_id()
        document_id = self._page_owner_id(key)
        _, page_id = self.engine.resolve_detail_page(document_id)
        if not page_id:
            raise MindMapError("此节点没有详情页")
        self._prepare_page_navigation()
        _, page_id = self.engine.resolve_detail_page(document_id)
        if not page_id:
            raise MindMapError("此节点没有详情页")
        self.select_nodes([key])
        self._switch_page(page_id, detail_origin=(self.current_page_id, self.current_inspiration_root_id, key))

    @document_interaction
    def create_detail_page(self):
        """为当前树节点或单选图节点添加详情并进入，返回新页面 ID。

        无参数；入口与子导图根共用同一详情，从根创建时使用当前外观并归属
        最外层入口，返回详情后恢复发起页。纯图片、只读、已有详情或详情页内目标及输入法候选抛出
        MindMapError，纯图片检查先于草稿提交。仅在 GUI 线程、画布存活时调用；
        页面由文档管理，切页会释放旧图元，外部只保存稳定页面 ID。
        """
        return self._create_owned_tree_page("detail")

    @document_interaction
    def delete_detail_page(self):
        """确认详情删除范围，保留入口、原分支及子导图；取消不触碰文档或历史。"""
        self._ensure_editable()
        key = self._page_owner_id(self.current_node_id(), require_selection=True)
        _, page_id = self.engine.resolve_detail_page(key)
        if not page_id:
            raise MindMapError("此节点没有详情页")
        page = self._book_document.detail_pages[page_id]
        count = len(self._book_document.owned_descendants(page.root_id))
        if self._confirm_page_deletion(
                "删除详情页", f"将删除此详情页及其 {count} 个节点，保留入口节点、原分支和子导图。\n删除后可以撤销。"):
            self.engine.remove_detail_page(key)

    def return_to_parent_page(self) -> None:
        """提交有效草稿并返回上一级，输入法候选未完成时保留当前页。

        附页优先回到有效的引用或详情来源，否则沿最新归属返回。图内入口转换为
        父图的局部 ID，再选中并显示该节点。只读允许返回，切页不产生内容历史。
        """
        reference = self._reference_return_origin()
        if reference is not None:
            self._prepare_page_navigation()
            if self._reference_return_origin() != reference:
                raise MindMapError("引用来源已变化，请重新导航")
            self._switch_page(reference.page_id, inspiration_root_id=reference.inspiration_root_id)
            if not self.is_node_selected(reference.node_id):
                self._locate_page_node(reference.node_id)
            return
        if self._current_page_id is None:
            return
        origin = self._detail_return_origin()
        if origin is not None:
            self._prepare_page_navigation()
            if self._detail_return_origin() == origin:
                self._switch_page(origin[0], inspiration_root_id=origin[1])
                if origin[2] in self._document.nodes and (
                        not self.is_node_selected(origin[2]) or self.graph is not None):
                    self._locate_page_node(origin[2])
                return
        if self.current_page_kind == "inspiration":
            self._prepare_page_navigation()
            self._switch_page(None)
            return
        self._prepare_page_navigation()
        owner = self._attached_page_owner(self.current_page_id)
        page = self.engine.node_page_id(owner)
        locate = self.graph is not None or parse_graph_page_id(page) is not None
        self._switch_page(page, inspiration_root_id=self._inspiration_root_for(owner))
        if locate and (key := self._local_page_owner(owner)) is not None:
            self._locate_page_node(key)

    @document_interaction
    def delete_submap(self):
        """确认影响范围后删除所有下级页面，取消不改变内容、选择和历史。"""
        self._ensure_editable()
        key = self._page_owner_id(self.current_node_id(), require_selection=True)
        node = self.engine.get_node(key)
        if not node.submap_id:
            raise MindMapError("此节点没有子导图")
        root = self._book_document.submaps[node.submap_id].root_id
        nodes = self._book_document.owned_descendants(root)
        count = 1 + sum(bool(self._book_document.nodes[item].submap_id) for item in nodes)
        details = sum(bool(self._book_document.nodes[item].detail_page_id) for item in nodes)
        graphs = sum(GRAPH_PAGE_TYPE in self._book_document.nodes[item].extension_pages for item in nodes)
        if self._confirm_page_deletion(
                "删除子导图",
                f"将删除 {count} 张子导图、{details} 张详情页、{graphs} 张图、{len(nodes)} 个节点，"
                "保留入口节点及其详情页。\n删除后可以撤销。"):
            self.engine.remove_submap(key)

    def _confirm_page_deletion(self, title: str, message: str) -> bool:
        """确认附页删除范围，核对输入检查前后的文档、页面和编辑权限。

        对话框关闭后才尝试提交有效草稿；若此期间发生内容变更，调用方须重新计算
        删除范围。取消直接返回 False，保存标记变化不影响已确认的内容版本。
        """
        def context():
            return self.engine.document_generation, self._branch_content_revision, self.current_page_id

        expected = context()
        choice = QMessageBox.question(self, title, message,
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if choice != QMessageBox.StandardButton.Yes:
            return False
        self._ensure_editable()
        if self._disposed or expected != context():
            raise MindMapError("确认期间导图发生变化，请重新删除")
        self._prepare_page_navigation()
        if self._disposed or expected != context():
            raise MindMapError("确认期间导图发生变化，请重新删除")
        self._ensure_editable()
        return True

    def _page_path_entries(self, node_id: str | None = None) -> list[PathEntry]:
        """从完整祖先链提取页面路径，保留所有图、子导图和详情层级。

        每项保留原有页面和文档节点 ID，普通祖先省略，独立想法使用游离根。
        node_id 省略时取当前页，传入文档节点 ID 时查询该节点所在的页。返回新列表
        供面包屑、溢出菜单、失效页回退和灵感目标选择共用，不修改引擎路径。
        """
        if node_id is not None:
            path = self.engine.node_path(node_id)
        elif self.graph is not None:
            summary = self.engine.page_summary(self.current_page_id)
            path = summary.path if summary is not None else ()
        else:
            path = self.engine.node_path(self._document.root_id) if self._document.root_id else ()
        pages = [entry for entry in path if entry.page_root and entry.page_id != self.engine.inspiration_id]
        if path and path[0].page_id == self.engine.inspiration_id:
            pages.insert(0, path[1])
        return pages

    def _detail_return_origin(self):
        """借用当前详情的有效来源；来源删除后立即丢弃，不因撤销而复活旧导航。

        返回（页面 ID，想法根 ID，入口 ID）或 None；None 页面 ID 表示有效的主导图。
        仅查询本画布的临时状态，不修改文档或缓存的视图现场。
        """
        origin = self._detail_origin
        if self.current_page_kind != "detail" or origin is None:
            return None
        page, root, entry = origin
        graph_owner = parse_graph_page_id(page)
        owner = self._attached_page_owner(self.current_page_id)
        invalid_graph = graph_owner is not None and self.engine.graph_node_location(owner) != (graph_owner, entry)
        if (not self._book_document.has_page(page) or page == self.current_page_id
                or self._book_document.page_kind(page) == "detail"
                or invalid_graph
                or page == self.engine.inspiration_id and root not in self._book_document.inspiration.root_ids):
            self._detail_origin = None
            return None
        return origin

    def _reference_return_origin(self):
        """确认来源仍在原页并指向当前根；删除、迁移或换绑后丢弃过期返回点。"""
        origin = self._reference_origin
        if origin is None:
            return None
        node = self._book_document.nodes.get(origin.node_id)
        if (node is None or node.page_reference_root_id != self._document.root_id
                or not self._book_document.has_page(origin.page_id)
                or self.engine.node_page_id(origin.node_id) != origin.page_id
                or origin.inspiration_root_id is not None
                and self._inspiration_root_for(origin.node_id) != origin.inspiration_root_id):
            self._reference_origin = None
        return self._reference_origin

    def _back_button_text(self, *, reference_return=False):
        """按实际返回目标生成提示，区分主导图、所属想法及不同层级的附属页面。"""
        if reference_return:
            return "返回引用节点"
        if self.current_page_id is None:
            return "已在主导图"
        if self.current_page_kind == "graph":
            return "返回所属节点"
        if self.current_page_kind == "inspiration":
            return "返回主导图"
        origin = self._detail_return_origin()
        if origin is not None:
            return {"main": "返回主导图", "inspiration": "返回所属想法",
                    "submap": "返回所属子导图", "graph": "返回图节点"}[self._book_document.page_kind(origin[0])]
        owner = self._book_document.page_record(self.current_page_id).owner_id
        parent_kind = self._book_document.page_kind(self.engine.node_page_id(owner))
        return {"main": "返回主导图", "inspiration": "返回所属想法",
                "submap": "返回所属子导图" if self.current_page_kind == "detail" else "返回上级导图",
                "detail": "返回所属详情页", "graph": "返回图节点"}[parent_kind]

    def navigation_page_entries(self, node_id: str | None = None) -> list[PathEntry]:
        """按导图路径栏规则返回当前页或指定节点所属页的可点击路径。

        仅保留各级页面入口和独立想法根，详情页附带类型后缀。节点文档可以
        在返回的新列表末尾追加所属节点和文档，不改变画布的路径、选区或视口。
        """
        return [replace(entry, text=f"{entry.text} · 详情")
                if self._book_document.page_kind(entry.page_id) == "detail" else entry
                for entry in self._page_path_entries(node_id)]

    def _sync_navigation(self) -> None:
        """刷新树页和图页共用的路径项、回退链及按钮状态。

        树页以当前页根结束，图页在所属页的路径后追加带标题的图页项。路径由
        实际归属和稳定标识决定，同名项仍可分别跳转，选择只影响数量提示。
        提交事件完成读模型更新后调用，保证改名或迁移后路径和回退目标一致。
        """
        if (not hasattr(self, "_document") or self._disposed
                or getattr(self, "_applying_engine_event", False)):
            return
        pages = self.navigation_page_entries()
        # 上级子图转换后，本页可能仍存在而归属路径已经改变；刷新回退链，避免
        # 之后删除本页时继续返回已经失效的祖先页面。灵感区空态也保留有效回退点。
        self._page_chain = ([self.current_page_id] if self.current_page_kind == "inspiration"
                            else [entry.page_id for entry in pages])
        reference_return = self._reference_return_origin() is not None
        back_text = self._back_button_text(reference_return=reference_return)
        self.path_navigation.back_button.setToolTip(back_text)
        self.path_navigation.back_button.setAccessibleName(back_text)
        self.path_navigation.set_path(pages, page_id=self._current_page_id,
                                      selection_count=self.selection_count,
                                      page_kinds={entry.page_id: self._book_document.page_kind(entry.page_id)
                                                  for entry in pages},
                                      reference_return=reference_return)
        self.path_navigation.set_ui_colors(ui_colors(self._ui_colors_override or self._document.theme))
        is_submap = self.current_page_kind == "submap"
        self.path_navigation.set_favorite_state(
            visible=is_submap,
            checked=is_submap and self.engine.is_submap_favorite(self._current_page_id),
            enabled=is_submap and self.editable and not self.is_editing)
