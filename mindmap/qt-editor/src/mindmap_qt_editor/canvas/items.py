"""交互节点与临时文本编辑器；静态绘制复用渲染包，修改交回宿主引擎。"""

from __future__ import annotations

from dataclasses import replace
from html import escape
from weakref import ref

from mindmap_core.layouts import resolve_tree_spacing
from mindmap_core.markdown import MARKDOWN_PAGE_TYPE
from mindmap_core.node_pages import GRAPH_PAGE_TYPE
from mindmap_qt_render import NodeVisual, paint_page_icon
from mindmap_qt_render.items import NodeItem as StaticNodeItem
from mindmap_qt_render.rendering import DEFAULT_TEXT_WIDTH, NODE_HORIZONTAL_PADDING
from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFontMetricsF,
    QKeySequence,
    QPainter,
    QPainterPath,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsTextItem,
    QStyle,
    QStyleOptionGraphicsItem,
)
from shiboken6 import isValid

from .image_decoration import image_shadow_bounds, paint_image_hover, paint_image_shadow

FOLD_HOVER_PADDING = 10.0
FOLD_HIDE_DELAY = 200


class FoldControlItem(QGraphicsObject):
    """节点外侧的折叠按钮；不参与正文选择、拖动、文字测量或图形导出。

    图元是节点的子项，自动跟随位置、缩放和拖动后的重排动画。鼠标由画布视图
    统一路由，图元自身不抢焦点、不抓取鼠标，连接正文的透明通道仅维持悬停。
    """

    def __init__(self, node_item):
        super().__init__(node_item)
        # Qt 的 parentItem 已负责按钮随父节点销毁；Python 只反向借用父节点。
        # 若这里强引用 node_item，会和 node_item.fold_control 形成循环，使已从
        # 场景移除的父子图元滞留到 GC；GC 可能在另一个图元的 Qt 构造回调中重入，
        # 此时再析构旧的 QGraphicsObject 父子树会触发原生访问冲突。
        self._node_item_ref = ref(node_item)
        self.direction = "right"
        self._rect = QRectF()
        self._bounds = QRectF()
        self._hit_path = QPainterPath()
        self.setZValue(1)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.sync()

    @property
    def node_item(self) -> NodeItem | None:
        """借用仍有效的父节点；外部保留按钮包装对象也不延长父节点生命周期。

        父节点的 Python 或 Qt 对象已经释放时返回 None，迟到的显示、命中及权限
        查询直接忽略，禁止再访问已经失效的 PySide 包装对象。
        """
        item = self._node_item_ref()
        return item if item is not None and isValid(item) else None

    def sync(self) -> None:
        """同步当前节点的数量、方向及可见性，不读取或复制整份引擎文档。

        正文视觉可在不同节点之间共享，且同为非叶子时增加子节点未必更换视觉；
        因此宿主每次同步节点实体后均调用本接口，计数只取当前 children 的长度。
        """
        item = self.node_item
        if item is None:
            return
        self.direction = item.owner._fold_direction(item.node.id) if item.owner is not None else "right"
        rect = item.visual.fold_rect(
            self.direction, child_count=0 if item.node.expanded else len(item.node.children)
        )
        if rect != self._rect:
            self.prepareGeometryChange()
            self._rect = rect
            if self.direction == "left":
                bridge = QRectF(-4, 0, 4, item.visual.height)
            elif self.direction == "down":
                bridge = QRectF(0, item.visual.height, item.visual.width, 4)
            else:
                bridge = QRectF(item.visual.width, 0, 4, item.visual.height)
            self._hit_path = QPainterPath()
            # 通道覆盖正文整条外缘，徽标四角也只维持悬停，使斜向移入圆圈时
            # 不会经过命中空洞；实际点击仍由 contains_button 检查圆角轮廓。
            self._hit_path.addRect(rect)
            self._hit_path.addRect(bridge)
            self._bounds = self._hit_path.boundingRect().adjusted(-1, -1, 1, 1)
        self.setToolTip("收起子节点" if item.node.expanded else f"展开 {len(item.node.children)} 个子节点")
        self.sync_visibility()
        self.update()

    def sync_visibility(self) -> None:
        """同步绘制状态；悬停移出后的 200 毫秒内保留按钮，收起计数始终显示。"""
        item = self.node_item
        if item is None:
            return
        visible = bool(item.owner is not None and not item.owner._disposed and item.node.children and (
            not item.node.expanded or item.hovered or item.isSelected() or item._fold_hide_pending
        ))
        if visible != self.isVisible():
            self.setVisible(visible)
            if item.owner is not None:
                item.owner.view._update_selection_decoration()

    def hover_distance(self, scene_position, scale: float) -> float | None:
        """返回指针到按钮或出线短段的屏幕距离，不依赖按钮是否显示。

        本接口只负责悬停识别，不改变文档，也不把连线变成折叠点击区域。内置树的
        分叉位于父子间隔前半段，热区覆盖节点出口到半间距及分叉附近；向左、向下
        使用相同几何镜像。线两侧与按钮周围额外保留 10 个视口像素，缩放只换算
        检测尺寸，不重新测量节点或建立整图索引。透明连接通道仍维持斜向移动。
        """
        item = self.node_item
        if item is None or item.owner is None or item.owner._disposed or not item.node.children:
            return None
        local = self.mapFromScene(scene_position)
        if self._hit_path.contains(local):
            return 0.0

        def distance(rect):
            dx = max(rect.left() - local.x(), 0.0, local.x() - rect.right())
            dy = max(rect.top() - local.y(), 0.0, local.y() - rect.bottom())
            return (dx * dx + dy * dy) ** 0.5

        closest = distance(self._rect)
        if item.node.expanded:
            config = item.owner.document_view.layout
            # 内置布局的分叉热区跟随实际父子间距，数值自定义后也不伸入子节点。
            # 扩展算法沿用原有紧凑标记，不解释其专有 options。
            reach = (resolve_tree_spacing(config)[0] / 2 if config.algorithm_id == "tree"
                     else 16.0 if config.compact else 32.0)
            if self.direction == "left":
                stem = QRectF(-reach, item.visual.height / 2, reach, 0)
            elif self.direction == "down":
                stem = QRectF(item.visual.width / 2, item.visual.height, 0, reach)
            else:
                stem = QRectF(item.visual.width, item.visual.height / 2, reach, 0)
            closest = min(closest, distance(stem))
            document = item.owner.document_view
            if document.layout.direction == "both" and item.node.id == document.root_id:
                # 根按钮保持原来的右侧位置，左侧实际分支附近也能唤出同一个按钮。
                closest = min(closest, distance(QRectF(-reach, item.visual.height / 2, reach, 0)))
        pixels = closest * scale
        return pixels if pixels <= FOLD_HOVER_PADDING else None

    def can_activate(self) -> bool:
        """实时检查修改权限；编辑、拖动或释放组件后不得提交折叠命令。"""
        item = self.node_item
        owner = item.owner if item is not None else None
        return bool(owner is not None and not owner._disposed and owner.editable
                    and owner.editor is None and not owner.view.node_drag.active
                    and item.node.children)

    def button_rect(self) -> QRectF:
        """返回与绘制一致的按钮矩形；坐标相对于所属节点，透明连接通道不在其中。"""
        return QRectF(self._rect)

    def contains_button(self, scene_position) -> bool:
        """以场景坐标检查实际圆角按钮，防止透明悬停通道被当成点击或拖动入口。"""
        if self.node_item is None:
            return False
        path = QPainterPath()
        path.addRoundedRect(self._rect, 10, 10)
        return self.isVisible() and path.contains(self.mapFromScene(scene_position))

    def boundingRect(self):
        """边界覆盖圆角按钮描边及透明悬停通道，不改变父节点正文边界。"""
        return QRectF(self._bounds)

    def shape(self):
        """返回按钮与连接通道的联合轮廓；实际点击仍由 contains_button 单独判定。"""
        return self._hit_path

    def paint(self, painter, option, widget=None):
        """借用统一描画入口及场景当前底色，仅绘制按钮，不修改任何文档状态。"""
        item = self.node_item
        if item is None:
            return
        item.visual.paint_fold_control(
            painter, item.node, rect=self._rect, background=self.scene().backgroundBrush().color()
        )


class PageControlItem(QGraphicsObject):
    """节点内的页面、链接和附件入口；共用正式几何，静态导出只绘制图形。"""

    _kinds = {
        "detail": ("detail_page_id", "查看详情页"),
        "submap": ("submap_id", "进入子导图"),
        "reference": ("page_reference_root_id", "打开引用页面"),
        "extension": ("extension_pages", "打开扩展详情"),
        "markdown": ("extension_pages", "打开 Markdown 文档"),
        "graph": ("extension_pages", "打开图"),
        "hyperlink": ("hyperlink", "打开链接"),
        "attachment": ("attachment", "打开附件"),
        "svg_import": (None, "正在导入 SVG…"),
    }

    def __init__(self, node_item, *, kind="submap", pending=False):
        """创建不抢焦点的页面入口；命中和导航由视图路由，子图元只维护悬停。"""
        super().__init__(node_item)
        self.kind = kind
        self.field_name, self.label = self._kinds[kind]
        self._node_item_ref = ref(node_item)
        self._rect = QRectF()
        self._pending = False
        self.hovered = False
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(True)
        self.setZValue(2)
        self.setToolTip(self.label)
        self.sync(pending=pending)

    @property
    def node_item(self):
        """借用仍有效的所属节点；页面切换后迟到的悬停事件不得访问已销毁对象。"""
        item = self._node_item_ref()
        return item if item is not None and isValid(item) else None

    def sync(self, *, pending=False):
        """按正式或编辑预览视觉同步命中矩形，并从当前节点更新提示文本。

        pending 表示尚未完成的附件或 SVG 导入。网址读自当前节点，转义后交给 Qt 提示框，
        避免同一份共享视觉复用旧地址，也避免把网址中的字符解释成富文本标签。
        调用应在 GUI 线程进行，图元已销毁时直接返回，不写入文档或触发点击。
        """
        item = self.node_item
        if item is None:
            return
        self._pending = pending
        if pending:
            # 临时徽标位于卡片右上角，给正文和折叠按钮留出操作空间。
            card = item.visual.card_rect()
            if self.kind == "svg_import":
                width = QFontMetricsF(item.visual.tag_font).horizontalAdvance(self.label) + 16
                rect = QRectF(card.right() - width, card.top() - 26, width, 24)
            else:
                rect = QRectF(card.right() - 24, card.top() - 20, 24, 24)
        else:
            rect = item.visual.page_control_rect(self.kind)
        if rect != self._rect:
            self.prepareGeometryChange()
            self._rect = rect
        self.setVisible(pending or self.kind in item.visual.page_kinds)
        if self.kind == "attachment":
            attachment = item.node.attachment
            self.setToolTip("正在导入附件…" if pending else attachment.name if attachment else self.label)
        elif self.kind == "hyperlink":
            url = item.node.hyperlink
            self.setToolTip(f"<qt>{escape(url)}</qt>" if url else self.label)
        if not self.isVisible():
            self.hovered = False
        self.update()

    def can_activate(self):
        """只读仍允许导航；文字编辑、拖动和销毁期间的迟到点击保持原位。"""
        item = self.node_item
        if self.field_name is None or self._pending or not (
                item and item.owner and not item.owner._disposed and not item.owner._applying_engine_event
                and (item.owner.editor is None or self.kind == "attachment") and not item.owner.view.node_drag.active):
            return False
        if self.kind == "graph":
            return GRAPH_PAGE_TYPE in item.node.extension_pages
        if self.kind == "markdown":
            return MARKDOWN_PAGE_TYPE in item.node.extension_pages
        if item.owner.graph is not None:
            return bool(getattr(item.node, self.field_name))
        target = (item.owner.engine.resolve_detail_page(item.node.id)[1] if self.kind == "detail"
                  else getattr(item.node, self.field_name))
        return bool(target)

    def boundingRect(self):
        """返回共享视觉计算的点击区域副本；纯图片按钮可随图片尺寸缩小。"""
        return QRectF(self._rect)

    def hoverEnterEvent(self, event):
        """仅高亮当前入口，继续由画布维护节点悬停、折叠按钮和指针形状。"""
        self.hovered = True
        self.update()
        event.accept()

    def hoverLeaveEvent(self, event):
        """移出时清除临时底色，不触碰选择、正文或文档修订。"""
        self.hovered = False
        self.update()
        event.accept()

    def paint(self, painter, option, widget=None):
        """绘制共享页面图形及可操作时的悬停底色，不使用画布底色覆盖节点。"""
        item = self.node_item
        if item is None:
            return
        if self._pending:
            colors = item.owner.ui_colors
            painter.save()
            painter.setBrush(QColor(colors.surface))
            painter.setPen(QColor(colors.border))
            painter.drawRoundedRect(self._rect.adjusted(1, 1, -1, -1), 5, 5)
            if self.kind == "svg_import":
                painter.setFont(item.visual.tag_font)
                painter.setPen(QColor(colors.muted))
                painter.drawText(self._rect, Qt.AlignmentFlag.AlignCenter, self.label)
            else:
                paint_page_icon(painter, self.kind, self._rect.adjusted(4, 4, -4, -4), colors.muted)
            painter.restore()
            return
        if self.hovered and self.can_activate():
            color = QColor(item.visual.page_icon_color if item.visual.page_icon_color is not None
                           else item.visual.text_color)
            color.setAlphaF(0.12)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(self._rect, 5, 5)
        item.visual.paint_page_control(painter, self.kind)


# 保留旧模块中的控件名字；三种入口由同一个 Qt 图元绘制并处理命中。
SubmapControlItem = PageControlItem


class NodeItem(StaticNodeItem):
    """交互节点转发编辑并绘制图片辅助效果，导出继续使用独立的静态图元。"""

    def __init__(self, node, visual, theme, owner=None):
        super().__init__(node, visual, theme, controls=False, page_controls=owner is None,
                         text_highlight=owner is None)
        self.owner = owner
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges, owner is not None)
        self.hovered = False
        self._fold_hide_pending = False
        self.fold_control = FoldControlItem(self) if owner is not None else None
        self.detail_page_control = PageControlItem(self, kind="detail") if owner is not None else None
        self.submap_control = SubmapControlItem(self) if owner is not None else None
        self.reference_control = None
        self.extension_control = None
        self.markdown_control = None
        self.graph_control = None
        self.hyperlink_control = None
        self.attachment_control = None
        self.svg_import_control = None
        self._sync_reference_control()
        self._sync_optional_page_controls()

    def boundingRect(self):
        """返回交互图元的重绘边界，纯图片额外覆盖画布投影。

        无参数，返回独立 QRectF；投影不计入正式图片尺寸、布局或命中路径。
        无宿主时复用静态边界。仅在 GUI 线程、图元存活期间由 Qt 查询，不修改
        文档、不保留外部对象，无正常业务异常。
        """
        bounds = super().boundingRect()
        if getattr(self, "owner", None) is not None and self.node.is_image_node:
            bounds = bounds.united(image_shadow_bounds(self.visual.image_rect))
        return bounds

    def update_content(self, node, visual, theme):
        """同步借用的节点、视觉和主题，返回 None，纯图片类型变化时更新 Qt 边界。

        三个参数必须来自同一正式快照，生命周期沿用静态图元接口；只在所属 GUI
        线程、图元存活时调用。不修改参数或文档，不产生历史，无正常业务异常。
        """
        if self.node.is_image_node != node.is_image_node:
            self.prepareGeometryChange()
        super().update_content(node, visual, theme)
        if self.owner is not None:
            self.owner.view._update_selection_decoration()

    def paint(self, painter, option, widget=None):
        """绘制正式内容及画布专用的图片投影、悬停轮廓，返回 None。

        painter、option、widget 为 Qt 当前 GUI 绘制过程借用，不缓存或转移所有权。
        纯图片的投影避开图片内部，选中时沿用蓝色轮廓及视图的缩放手柄；无宿主
        时复用静态绘制；有宿主的文本节点由视图前景绘制间隔外框，正式边框保持
        原样。宿主释放后不绘制辅助效果，不写文档或资源，
        不改变导出视觉，无正常业务异常。
        """
        decorated = self.owner is not None and not self.owner._disposed and self.node.is_image_node
        if decorated:
            background = self.scene().backgroundBrush().color()
            paint_image_shadow(painter, self.visual.image_rect, background)
        super().paint(painter, option, widget)
        if decorated and self.hovered and not self.isSelected():
            paint_image_hover(painter, self.visual.image_rect, background)

    def set_hovered(self, hovered: bool, *, immediate: bool = False) -> None:
        """同步折叠按钮及纯图片的悬停状态，返回 None，不改变文档或选择。

        hovered 指定是否进入热区；折叠按钮移出后延迟 200 毫秒隐藏，纯图片细轮廓
        立即消失。immediate 用于手势中断或文档刷新，立即清除旧按钮状态。定时器
        由视图统一管理，节点只保存临时标记，重复移动不会重启倒计时。仅在 GUI
        线程、图元及宿主存活时调用，不保留输入对象，无正常业务异常。
        """
        changed = self.hovered != hovered
        self.hovered = hovered
        if hovered or immediate:
            if self.owner is not None:
                self.owner.view._cancel_fold_hide(self)
        elif changed and self.fold_control is not None and self.fold_control.isVisible():
            if self.node.expanded and not self.isSelected():
                self.owner.view._defer_fold_hide(self)
        if self.fold_control is not None and (changed or immediate):
            self.fold_control.sync_visibility()
        if changed and self.node.is_image_node:
            self.update()

    def sync_fold_control(self) -> None:
        """宿主同步实体及布局后更新内外侧控件，共用正式或草稿的测量边界。"""
        if self.owner is not None and self._fold_hide_pending and (not self.node.children or not self.node.expanded):
            self.owner.view._cancel_fold_hide(self)
        if self.fold_control is not None:
            self.fold_control.sync()
        if self.submap_control is not None:
            self.submap_control.sync()
        if self.detail_page_control is not None:
            self.detail_page_control.sync()
        self._sync_reference_control()
        self._sync_optional_page_controls()

    def _sync_reference_control(self):
        """只为有过引用的图元创建按钮；隐藏后复用，避免大图普通节点增加 Qt 对象。"""
        if self.reference_control is not None:
            self.reference_control.sync()
        elif self.owner is not None and "reference" in self.visual.page_kinds:
            self.reference_control = PageControlItem(self, kind="reference")

    def _sync_optional_page_controls(self):
        """同步可选入口和导入状态，隐藏后的控件可复用。"""
        pending_kind = self.owner._pending_file_kind(self.node.id) if self.owner is not None else None
        for kind, attr in (("extension", "extension_control"), ("graph", "graph_control"),
                           ("markdown", "markdown_control"),
                           ("hyperlink", "hyperlink_control"),
                           ("attachment", "attachment_control"), ("svg_import", "svg_import_control")):
            control = getattr(self, attr)
            pending = kind == pending_kind and (kind != "attachment" or self.node.attachment is None)
            if control is not None:
                control.sync(pending=pending)
            elif self.owner is not None and (kind in self.visual.page_kinds or pending):
                setattr(self, attr, PageControlItem(self, kind=kind, pending=pending))

    def itemChange(self, change, value):
        result = super().itemChange(change, value)
        if getattr(self, "owner", None) is not None and change in (
            QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged,
            QGraphicsItem.GraphicsItemChange.ItemTransformHasChanged,
            QGraphicsItem.GraphicsItemChange.ItemScaleHasChanged,
            QGraphicsItem.GraphicsItemChange.ItemRotationHasChanged,
            QGraphicsItem.GraphicsItemChange.ItemVisibleHasChanged,
            QGraphicsItem.GraphicsItemChange.ItemOpacityHasChanged,
        ):
            self.owner.view._update_selection_decoration()
        if change == QGraphicsItem.GraphicsItemChange.ItemSelectedHasChanged:
            control = getattr(self, "fold_control", None)
            if control is not None:
                control.sync_visibility()
        return result

    def mouseDoubleClickEvent(self, event):
        if self.owner:
            self.owner.begin_edit(self.node.id)
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)


class NodeEditor(QGraphicsTextItem):
    """无边框原地编辑器；草稿尺寸只影响画面，提交时才生成一次引擎命令。

    编辑器复用节点的字体、正文位置和宽度策略，以真实文本布局调整圆角外框。
    中文候选属于临时草稿，参与尺寸计算但不写入节点或撤销历史。
    """

    def __init__(self, owner, node, visual):
        """以正式视觉的字体和正文宽度创建独立草稿，统一编辑前后的排版度量。

        owner 提供画布及提交入口，node 提供标识、原文和宽度策略，
        visual 为工厂发布的只读视觉。编辑器继承其抗锯齿、像素对齐及字体样式，
        文本文档启用相同的设计度量，避免进入编辑时因设备像素取整改变换行。
        构造不修改节点、共享视觉或撤销历史，实例由画布在 GUI 线程管理。
        """
        super().__init__()
        self.owner, self.node_id = owner, node.id
        self.composing = False
        self.finishing = False
        self.base_layout = owner.layout_result
        self.preview_visual = visual
        self._preedit = ""
        self._syncing_geometry = False
        self.sync_base_visual(node, visual)
        self.setZValue(20)
        self.setFont(visual.font)
        self.setDefaultTextColor(visual.text_color)
        self.setPlainText(node.text)
        self.document().setDocumentMargin(0)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        option.setUseDesignMetrics(True)
        self.document().setDefaultTextOption(option)
        self.setTextWidth(visual.text.textWidth())
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextEditorInteraction)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        cursor = self.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        self.setTextCursor(cursor)
        self.document().contentsChanged.connect(self.sync_geometry)
        self.document().documentLayout().documentSizeChanged.connect(self.sync_geometry)

    def paint(self, painter, option, widget=None):
        """仅移除 Qt 默认的虚线焦点框，保留真实焦点、光标及文字选择绘制。

        拷贝样式参数再清除绘制标记，避免影响其他图元；键盘和输入法仍由原生
        文本控件处理。编辑状态统一由视图中的间隔外框表达，即使正文获得焦点或
        选择暂时变化也保持高亮，外框跟随草稿尺寸更新。
        painter 为当前活动绘图器，option 和 widget 沿用 Qt 图元接口；独立绘制
        时也显式启用文字抗锯齿，正常完成或异常时均恢复调用方的绘图状态。
        """
        text_option = QStyleOptionGraphicsItem(option)
        text_option.state &= ~QStyle.StateFlag.State_HasFocus
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            super().paint(painter, text_option, widget)
        finally:
            painter.restore()

    def sync_base_visual(self, node, visual: NodeVisual) -> None:
        """按同一正式快照中的节点和视觉重算草稿几何，保留输入、选区和候选状态。

        由所属 GUI 线程在初始化或分屏同步后调用。固定宽度取可排版的正式内容区，
        自动宽度取节点样式中的换行上限。调用不修改正式视觉或提交正文。
        """
        self._base_visual = visual
        self._max_width = float(node.style.get("width", DEFAULT_TEXT_WIDTH))
        self._fixed_width = (visual.width - visual.page_controls_width - visual.task_width - 2 * NODE_HORIZONTAL_PADDING
                             if "fixed_width" in node.style else None)
        self.sync_geometry(force=True)

    def sync_geometry(self, *_args, force=False):
        """按当前正文及候选实时换行、调整节点，不复制或修改引擎中的文档。

        setTextWidth 会同步发送文档尺寸信号，使用重入保护合并这轮测量。图片
        保留位置，标签和备注跟随正文高度平移；共享的正式 NodeVisual 始终只读。
        """
        if (self._syncing_geometry or self.finishing or self.owner._disposed
                or self.owner.editor is not self):
            return
        self._syncing_geometry = True
        try:
            metrics = QFontMetricsF(self.font())
            width = self._fixed_width
            if width is None:
                text = self.toPlainText()
                if self._preedit:
                    # 先把 UTF-16 光标位置换算为 Python 下标，供包含表情的候选文字测量。
                    prefix = text.encode("utf-16-le")[:self.textCursor().position() * 2]
                    position = len(prefix.decode("utf-16-le"))
                    text = text[:position] + self._preedit + text[position:]
                natural = max((metrics.horizontalAdvance(line) for line in text.splitlines()), default=40)
                width = max(36, min(self._max_width, natural + 3))
            if self.textWidth() != width:
                self.setTextWidth(width)
            base = self._base_visual
            size = self.document().size()
            height = max(metrics.height(), size.height())
            delta = height - max(metrics.height(), base.text.size().height())
            tags = [(value, rect.translated(0, delta)) for value, rect in base.tags]
            padding = NODE_HORIZONTAL_PADDING
            node_width = max([size.width() + 2 * padding + base.task_width,
                              *(rect.right() + padding for _, rect in tags)])
            if base.image is not None:
                node_width = max(node_width, base.image_rect.right() + padding)
            # 页面按钮区与最小高度使用正式测量的同一入口；取消或缩短草稿时
            # 减去旧的居中留白，避免按钮区被当作文字宽度或被反复追加。
            visual = replace(base, text=self.document(), tags=tags).with_content_size(
                node_width, (base.content_height or base.height) + delta,
            )
            self.preview_visual = visual
            self.owner._update_edit_preview(self, force=force)
        finally:
            self._syncing_geometry = False

    def inputMethodEvent(self, event):
        self._preedit = event.preeditString()
        self.composing = bool(self._preedit)
        super().inputMethodEvent(event)
        # 只有候选改变时不一定发出正文变更信号，仍需按预编辑布局更新外框。
        self.sync_geometry()

    def keyPressEvent(self, event):
        # 先处理图片和带格式的文字。普通纯文本交还 Qt 的编辑器粘贴。
        if event.matches(QKeySequence.StandardKey.Paste) and self.owner._paste_editor_clipboard():
            event.accept()
            return
        if self.composing and event.key() in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Tab,
            Qt.Key.Key_Escape,
        ):
            # 输入法通常先消费候选确认键；仍送达图元的按键不得插入换行或结束编辑。
            # 预编辑文本的最终提交/取消只根据后续 QInputMethodEvent 更新。
            event.accept()
        elif event.key() == Qt.Key.Key_Escape:
            self.owner.finish_edit(commit=False)
            event.accept()
        elif (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab)
            and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self.owner.finish_edit(commit=True)
            event.accept()
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        # 弹出菜单只是临时借用键盘焦点，关闭后仍回到当前文字草稿。
        # 尤其导图设置菜单需要在编辑期间保留禁用状态，不能因打开菜单而自动
        # 提交正文并解锁文档设置；真正切换到其他控件时仍沿用失焦提交规则。
        if event.reason() == Qt.FocusReason.PopupFocusReason:
            return
        if not self.finishing:
            # 焦点事件返回后再移除图元，避免在 Qt 虚函数调用栈中销毁编辑器。
            QTimer.singleShot(
                0, lambda: self.owner.finish_edit(commit=True) if self.owner.editor is self else None
            )
