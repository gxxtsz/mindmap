"""复用宿主大纲侧栏的 Markdown 标题树。"""

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QTreeWidgetItem

from ..panels._sidebar_tree import SidebarTreeWidget


class MarkdownOutline(SidebarTreeWidget):
    """显示当前文档的一级至六级标题。跳转参数是文档顺序，与标题是否重名无关。"""

    jump = Signal(int)
    state_changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        # 首次收到标题清单后再决定是否显示空提示，避免加载期间误报没有标题。
        self.setup_outline("文档中还没有标题", max_depth=6, default_depth=None)
        self.setAccessibleName("Markdown 文档大纲")
        self._items = []
        self._depths = []
        self._manual: dict[int, bool] = {}
        self._active = -1
        self.itemClicked.connect(self._jump)
        self.itemActivated.connect(self._jump)
        self.itemCollapsed.connect(self._expansion_changed)
        self.itemExpanded.connect(self._expansion_changed)

    def _jump(self, item, _):
        index = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(index, int):
            self.jump.emit(index)

    def _expansion_changed(self, item):
        index = item.data(0, Qt.ItemDataRole.UserRole)
        self._manual[index] = item.isExpanded()
        self.highlight(self._active)
        self.state_changed.emit()

    def set_display_depth(self, depth: int | None) -> None:
        """按实际嵌套层数展示标题，允许选择 1～6 层或全部。只读标签也能使用。

        重选当前层级时清除手动展开和折叠，隐藏的分支也按预设重新初始化。
        此操作只改变侧栏，不跳转、不修改正文，也不进入导图的撤销历史。
        """
        self._select_depth(depth)
        self._manual.clear()
        self._apply_display_depth()
        self.state_changed.emit()

    def _apply_display_depth(self, *, scroll: int | None = None) -> None:
        """批量更新分支，避免将预设记成手动操作。标题重建后按展开后的范围恢复滚动。"""
        with QSignalBlocker(self):
            for index, item in enumerate(self._items):
                if item.childCount():
                    expanded = self.display_depth is None or self._depths[index] < self.display_depth
                    item.setExpanded(self._manual.get(index, expanded))
        self._refresh_accessible_rows()
        if scroll is not None:
            self.verticalScrollBar().setValue(scroll)
        self.highlight(self._active)

    def capture_state(self) -> dict:
        """保存本标签的预设和手动调整。自动折叠的标题由层级推导，无需逐条存储。"""
        return {
            "depth": self.display_depth,
            "collapsed": sorted(i for i, expanded in self._manual.items() if not expanded),
            "expanded": sorted(i for i, expanded in self._manual.items() if expanded),
        }

    def restore_state(self, state: dict) -> None:
        """在首批标题送达前恢复视图，旧记录只有折叠序号时仍默认显示所有层。"""
        depth = state.get("depth")
        self._select_depth(depth if type(depth) is int and 1 <= depth <= 6 else None)
        self._manual.clear()
        for key, expanded in (("collapsed", False), ("expanded", True)):
            indices = state.get(key)
            if isinstance(indices, list):
                self._manual.update({i: expanded for i in indices if type(i) is int and i >= 0})
        if self._items:
            self._apply_display_depth()

    def set_headings(self, headings: list) -> None:
        """按最近的较低级标题挂接子项，允许直接从一级跳到三级及空标题。"""
        scroll = self.verticalScrollBar().value()
        with QSignalBlocker(self):
            self.clear()
            self._items.clear()
            self._depths.clear()
            parents = [(0, self.invisibleRootItem())]
            for index, (level, text) in enumerate(headings):
                while len(parents) > 1 and parents[-1][0] >= level:
                    parents.pop()
                label = text.strip() or "未命名标题"
                item = QTreeWidgetItem(parents[-1][1], [label])
                item.setToolTip(0, f"{level} 级标题 · {label}")
                item.setData(0, Qt.ItemDataRole.UserRole, index)
                # 无一级标题或从一级跳至三级时，层数按树中的实际位置计算。
                self._depths.append(len(parents))
                parents.append((level, item))
                self._items.append(item)
            self.set_outline_empty(not self._items)
            self._manual = {i: expanded for i, expanded in self._manual.items()
                            if i < len(self._items) and self._items[i].childCount()}
        self._apply_display_depth(scroll=scroll)

    def highlight(self, index: int) -> None:
        """只更新当前项。上级折叠时标记最近的可见祖先，不强行展开或触发反向跳转。"""
        self._active = index
        if not 0 <= index < len(self._items):
            return
        item = self._items[index]
        parent = item.parent()
        while parent is not None:
            if not parent.isExpanded():
                item = parent
            parent = parent.parent()
        if self.currentItem() is not item:
            self.setCurrentItem(item)
            self.scrollToItem(item)
