"""思维导图大纲、Markdown 大纲和收藏共用的树形外观，模型和导航由各面板管理。"""

from __future__ import annotations

from math import ceil, floor

from PySide6.QtCore import QEvent, QPointF, QRect, Qt
from PySide6.QtGui import (
    QAccessible,
    QAccessibleTableModelChangeEvent,
    QAction,
    QActionGroup,
    QColor,
    QPainter,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QAbstractItemView, QLabel, QMenu, QTreeView, QTreeWidget, QVBoxLayout

from mindmap_qt_editor.icons import toolbar_icon
from mindmap_qt_editor.theme import UiColors, apply_ui_palette, menu_styles, scrollbar_styles

# 所有几何尺寸使用 Qt 逻辑像素，由 Qt 统一适配系统缩放。条目右侧留白同时
# 用于样式表和收藏的键盘焦点描边，避免描边越过条目底色的边界。
_INDENTATION = 16
_ROW_HEIGHT = 28
_FONT_SIZE = 12
ITEM_RIGHT_MARGIN = 8


class _SidebarTreeStyle:
    """为两种 Qt 树控件共用行、分支及主题绘制，选择与键盘输入交给各自的原生树。"""

    def __init__(self, parent=None):
        """设置通用行几何与视口行为，调用方负责安装模型并提供界面色板。"""
        super().__init__(parent)
        self._tree_colors: UiColors | None = None
        self.empty_label: QLabel | None = None
        self.depth_menu: QMenu | None = None
        self._branch_hover_position = None
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setIndentation(_INDENTATION)
        font = self.font()
        font.setPixelSize(_FONT_SIZE)
        self.setFont(font)
        self.setRootIsDecorated(True)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.collapsed.connect(self._refresh_accessible_rows)

    def setup_outline(self, empty_text: str, *, max_depth: int, default_depth: int | None) -> None:
        """在首次应用色板前初始化大纲视口、空提示和标题栏层级菜单。

        max_depth 指定当前大纲可选的最大层数，default_depth 为 None 时显示所有层。
        每棵树持有自己的动作和菜单，宿主只在标题栏展示活动大纲的入口。
        """
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setDragDropMode(QAbstractItemView.DragDropMode.NoDragDrop)
        self.setMinimumWidth(180)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.empty_label = QLabel(empty_text, self.viewport())
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        QVBoxLayout(self.viewport()).addWidget(self.empty_label)
        self.empty_label.hide()
        self.depth_menu = QMenu(self)
        self.depth_action = QAction(self)
        self.depth_action.setMenu(self.depth_menu)
        self._depth_group = QActionGroup(self)
        self._depth_actions = {}
        for depth in (None, *range(1, max_depth + 1)):
            action = self.depth_menu.addAction("显示所有层" if depth is None else f"显示{depth}层")
            action.setCheckable(True)
            action.setData(depth)
            self._depth_group.addAction(action)
            self._depth_actions[depth] = action
            action.triggered.connect(lambda checked=False, value=depth: self.set_display_depth(value))
        self._display_depth = default_depth
        self._select_depth(default_depth)

    @property
    def display_depth(self) -> int | None:
        """返回最近应用的层级预设。顶层为第 1 层，None 表示所有层，手动折叠不改预设。"""
        return self._display_depth

    def _select_depth(self, depth: int | None) -> bool:
        """校验并同步菜单勾选和标题提示，返回预设是否变化。重复选择时仍由各树重新展开。"""
        if depth is not None and (type(depth) is not int or depth not in self._depth_actions):
            raise ValueError(f"大纲显示层级必须为1～{len(self._depth_actions) - 1}的整数或 None")
        changed = depth != self._display_depth
        self._display_depth = depth
        self.depth_action.setText("所有层" if depth is None else f"{depth}层")
        self.depth_action.setToolTip(f"显示层级数：{self.depth_action.text()}")
        self._depth_actions[depth].setChecked(True)
        return changed

    def close_popups(self) -> None:
        """切换标签或释放页面时关闭本大纲的层级菜单，保留展开状态和选中项。"""
        if self.depth_menu is not None:
            self.depth_menu.close()

    def set_outline_empty(self, empty: bool) -> None:
        """切换大纲空提示，同时更新辅助说明，保留树模型和当前位置。"""
        self.empty_label.setVisible(empty)
        self.setAccessibleDescription(self.empty_label.text() if empty else "")

    def _refresh_accessible_rows(self) -> None:
        """收起分支后，让 Qt 按当前可见行重新建立辅助功能索引。

        Qt 6.12 的单分支收起会移除可见子行，却没有更新按行号缓存的辅助功能条目。
        Windows UI 自动化遍历后续兄弟项时，旧条目可能把遍历带回前面的行，阻塞界面。
        在 Qt 发出收起信号时立即使缓存失效，保留原生展开、收起、选择和键盘操作。
        """
        if QAccessible.isActive():
            event = QAccessibleTableModelChangeEvent(self, QAccessibleTableModelChangeEvent.ModelChangeType.ModelReset)
            QAccessible.updateAccessibility(event)

    def set_tree_colors(self, colors: UiColors) -> bool:
        """应用侧栏底色、条目状态、分支和滚动条配色，返回色板是否变化。

        调用方传入与外层卡片一致的色板，并按返回值同步自己的标题操作或菜单。
        色板只作用于当前树视图，重复应用同一色板时跳过重设样式，保留浏览现场。
        """
        if self._tree_colors == colors:
            return False
        self._tree_colors = colors
        dark = QColor(colors.surface).lightnessF() < 0.5
        self._guide_color = QColor("#45474b" if dark else "#dfe2e8")
        self._marker_color = QColor(colors.muted)
        self.setStyleSheet(
            f"QTreeView {{ background: {colors.surface}; color: {colors.text}; border: none; "
            "padding: 5px 7px; outline: none; }"
            f"QTreeView::item {{ height: {_ROW_HEIGHT}px; border: none; border-radius: 4px; "
            f"padding: 0 3px; margin-right: {ITEM_RIGHT_MARGIN}px; }}"
            f"QTreeView::item:hover {{ background: {colors.hover}; }}"
            f"QTreeView::item:selected {{ background: {colors.selected}; color: {colors.text}; }}"
            + scrollbar_styles(colors)
        )
        apply_ui_palette(self, colors)
        if self.empty_label is not None:
            self.empty_label.setStyleSheet(f"color: {colors.muted};")
        if self.depth_menu is not None:
            self.depth_action.setIcon(toolbar_icon("outline_depth", colors.muted, colors.muted, colors.text))
            self.depth_menu.setStyleSheet(menu_styles(colors))
            apply_ui_palette(self.depth_menu, colors)
        self.viewport().update()
        return True

    def drawBranches(self, painter, rect, index):
        """在 Qt 给出的整行分支区域绘制祖先竖线和本行标记。

        分支区域先铺面板底色，避免条目高亮延伸到缩进列。竖线贯穿各祖先列，
        延续到末尾子项的下边缘。本行最后一级按模型的子项状态绘制三角或圆点，
        标记中心由 Qt 的分支矩形计算，随布局方向和滚动同步移动。
        """
        colors = self._tree_colors
        indentation = self.indentation()
        if colors is None or not index.isValid() or indentation <= 0 or rect.isEmpty():
            return
        painter.save()
        try:
            painter.fillRect(rect, QColor(colors.surface))
            rtl = self.isRightToLeft()
            marker_x = rect.left() + indentation / 2 if rtl else rect.right() + 1 - indentation / 2
            marker_y = rect.top() + rect.height() / 2
            ancestors = max(0, rect.width() // indentation - 1)
            first_x = marker_x + indentation if rtl else rect.left() + indentation / 2

            # 深层树的分支矩形可能远宽于视口。先裁剪可见列号，使开销只与视口
            # 内的导线数量有关，无需遍历离屏祖先或访问模型的父级链。
            visible = rect.intersected(self.viewport().rect())
            first = max(0, ceil((visible.left() - first_x) / indentation))
            stop = min(ancestors, floor((visible.right() - first_x) / indentation) + 1)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            # 先取整设备像素再换回逻辑线宽，防止 150% 缩放时竖线被光栅器截细。
            ratio = painter.device().devicePixelRatioF()
            guide_width = max(1, floor(ratio + 0.5)) / ratio
            painter.setPen(QPen(self._guide_color, guide_width))
            for column in range(first, stop):
                x = first_x + column * indentation
                painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom() + 1))

            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._marker_color)
            if self.model().hasChildren(index):
                hover = self._branch_hover_position
                hovered = (
                    hover is not None
                    and rect.contains(hover)
                    and abs(hover.x() - marker_x) < indentation / 2
                )
                if self.isExpanded(index):
                    points = ((-3.5, -2.5), (3.5, -2.5), (0, 3)) if hovered else (
                        (-2.5, -1.5), (2.5, -1.5), (0, 2)
                    )
                else:
                    direction = -1 if rtl else 1
                    points = (
                        ((-2.5 * direction, -3.5), (-2.5 * direction, 3.5), (3 * direction, 0))
                        if hovered else
                        ((-1.5 * direction, -2.5), (-1.5 * direction, 2.5), (2 * direction, 0))
                    )
                painter.drawPolygon(QPolygonF([QPointF(marker_x + x, marker_y + y) for x, y in points]))
            else:
                painter.drawEllipse(QPointF(marker_x, marker_y), 2, 2)
        finally:
            painter.restore()

    def viewportEvent(self, event):
        """按视口坐标记录分支悬停，重绘新旧两行后交回 Qt 处理原生事件。

        滚动或重排后，鼠标仍位于同一屏幕位置，重绘时用当前行几何判断命中，
        避免把已经移动或失效的模型索引当作悬停目标。
        """
        if event.type() in (QEvent.Type.MouseMove, QEvent.Type.Leave):
            previous = self._branch_hover_position
            self._branch_hover_position = (
                event.position().toPoint() if event.type() == QEvent.Type.MouseMove else None
            )
            if previous != self._branch_hover_position:
                for position in (previous, self._branch_hover_position):
                    if position is not None:
                        rect = self.visualRect(self.indexAt(position))
                        if rect.isValid():
                            self.viewport().update(QRect(0, rect.top(), self.viewport().width(), rect.height()))
        return super().viewportEvent(event)


class SidebarTreeView(_SidebarTreeStyle, QTreeView):
    """供思维导图大纲和收藏侧栏安装独立模型的树视图。"""


class SidebarTreeWidget(_SidebarTreeStyle, QTreeWidget):
    """供 Markdown 大纲按标题顺序维护条目的树控件，沿用相同的绘制和命中几何。"""
