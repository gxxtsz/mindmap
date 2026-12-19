# Qt 渲染与图形导出

思维导图的 Qt 测量、静态绘制与图形导出。本包可以独立构建和安装，不依赖桌面外壳或停靠框架。

运行环境要求 Python 3.12 及以上、PySide6 `>=6.9,<7`。宿主先创建 `QApplication`，再在 GUI 线程调用图形接口。

## 目录

- [安装与依赖](#安装与依赖)
- [独立导出](#独立导出)
- [字体渲染](#字体渲染)
- [节点与附页标记](#节点与附页标记)

## 安装与依赖

在仓库根目录执行 `uv build --package mindmap-qt-render` 构建本包的源码发行包和 wheel。本包运行时依赖 `mindmap-core` 和 PySide6，从本地 wheel 安装时需让安装器能找到这些依赖。

## 独立导出

```python
from PySide6.QtWidgets import QApplication
from mindmap_core import MindMapDocument
from mindmap_core.layouts import create_default_layout_registry
from mindmap_qt_render import export_document

app = QApplication([])
document = MindMapDocument.new("独立渲染")
export_document(document, "导图.png", layout_registry=create_default_layout_registry())
```

- 接口根据后缀选择 PNG、SVG 或 PDF。传入 `expand_all=True` 可导出折叠节点的后代。`scale` 控制 PNG 分辨率，PNG 输出上限为四千万像素。

- 目标文件的父目录须已存在。输出先在内存完成，再原子替换文件，失败不会截断旧目标。

- 离屏导出可在创建应用前设置 `QT_QPA_PLATFORM=offscreen`。

- `VisualFactory` 维护文字及图片缓存，返回的 `NodeVisual` 只读共享。

- `NodeItem` 是静态图元，交互节点和文本编辑器由 Qt 编辑器的画布模块管理。

- `NodeVisual.paint(..., text_highlight=True)` 与 `NodeItem(..., text_highlight=True)` 默认保留独立宿主的文本选中及编辑描边。交互画布传入 False，将文本选中外框交给视图前景绘制；该开关不改变编辑正文隐藏、纯图片轮廓、测量和命中，未选中时的正式导出外观保持原样。

- 调用 `export_document()` 时须传入 `layout_registry`。可用 `mindmap_core.layouts.create_default_layout_registry()` 创建内置树布局注册表，也可注册自定义 `LayoutAlgorithm`。

## 字体渲染

### 字体策略

- `VisualFactory` 保留节点设置的字族、字号、粗体、斜体及下划线，统一使用 `QFont.StyleStrategy.PreferAntialias` 和 `QFont.HintingPreference.PreferNoHinting`，减轻非整数倍率下笔画过度贴合像素网格造成的生硬边缘。

- 标签、折叠计数和原地编辑沿用同一字体策略，系统字体回退及ClearType 仍由 Qt 和操作系统处理，不修改宿主的全局字体或系统设置。

### 度量与缓存

- 静态正文和原地编辑都启用 `QTextOption.setUseDesignMetrics(True)`。普通文本和源码输入使用同字体的 `QFontMetricsF`，Markdown 显示使用 Qt 排版后的自然宽度，使换行不依赖绘制时的像素取整。

- `style.fixed_width` 指定内容区的固定宽度，单位为逻辑像素。标签和图片附件按内容宽度排版，页面入口及内边距单独计入卡片尺寸。围栏代码允许折行，列表和表格的最小排版宽度纳入卡片尺寸。

- Markdown 代码使用等宽字体和与节点配色相配的底色。带语言的围栏使用 Pygments 设置语法颜色。LaTeX 公式使用 MathText 支持的语法，包含常见分式、根式、上下标和中文 `\text{}`。公式按逻辑像素参与测量，并以矢量路径绘制到画布、SVG 和 PDF，解析失败时显示源码。

- 节点尺寸可能随新度量略有变化，但改变画布倍率或设备像素比不会重新测量全图。

- 视觉缓存保存字体和文本布局，不保存节点位图，绘制时由 Qt 使用当前变换和设备像素密度生成字形；PNG、SVG、PDF 复用同一套视觉。

### 绘图状态

- 正文、标签、备注和折叠计数的独立绘制均显式开启文字抗锯齿；节点、文本及编辑器绘制在正常完成、提前返回或异常时恢复调用方的绘图状态，避免影响相邻图元。

## 节点与附页标记

### 图片测量

- 纯图片节点按 `image_width` 与资源像素比例测量，不受图文附件的文本宽度及限高影响，图片边界就是节点边界。

- `NodeVisual.image_only` 默认为 False。为 True 时保留原图透明度，隐藏正文和卡片背景，支持收藏描边、待办复选框和临时选中轮廓。
- `NodeVisual.task_checked` 为布尔值时在内容左侧绘制两态复选框。`task_width` 表示为复选框和间隔预留的宽度，`task_control_rect()` 返回节点局部坐标内的命中区域。普通节点的预留宽度为零，命中区域为空。画布、PNG、SVG 和 PDF 共用该矢量图形。

- 尺寸手柄和拖动预览由画布视图前景提供，不写入本包缓存，不进入正式 PNG、SVG、PDF 导出。

### 节点与折叠按钮

- 节点正文不再为内部折叠按钮预留额外宽度，图片与标签按相同规则测量。

- 节点内容区上下各保留 8 个逻辑像素，多行文字、图片、标签和备注按实际内容撑高；根节点、普通节点、原地编辑、拖动影像与图形导出共用相同的测量规则。

- `NodeVisual.fold_rect(direction="right", *, child_count=0)` 返回独立的外侧按钮矩形，支持右、左、下三种方向。`child_count=0` 对应展开时的减号，正数用于测量直接子节点计数的宽度。

- `paint_fold_control()` 与 `paint(..., controls=True)` 保留静态绘制入口，圆框、符号和数字跟随节点边框。

- 画布用独立子图元及当前场景底色绘制外侧折叠按钮；正式 PNG、SVG、PDF 导出关闭折叠控件。

### 附页图标与几何

- 详情页与子导图标记位于节点内部右侧，按详情、子导图排列，正式导出及拖动影像保留这些静态标记。

- 每个按钮占 32×32、图形占 16×16，按钮间隔 2、正文到按钮区间隔 8、右侧留白 14；有入口时节点最小高度为 36，单位均为 Qt 逻辑像素。

- `VisualFactory` 将页面存在状态纳入缓存键，测量时额外加入按钮区，不改变原有正文换行宽度；图标和命中矩形均使用 `NodeVisual.page_control_rect(kind)`。

- `NodeVisual.page_kinds` 仅保存页面类别，不持有页面 ID；`with_content_size(width, height)` 接收不含按钮区的原内容尺寸并返回新的只读视觉，供原地编辑复用，保证长短草稿不会重复追加按钮留白。

- `paint(..., page_controls=True)` 与 `NodeItem(..., page_controls=True)` 独立控制页面标记绘制，默认开启，不改变原 `controls` 折叠标记开关；画布有独立页面按钮子图元时关闭正文中的重复绘制。

- `page_icon_body(kind)` 提供 main、detail、submap 的共享 SVG 图形体，`paint_page_icon()` 在指定矩形直接绘制矢量图形，节点、路径栏和图形导出复用同一份定义。

- 新增视觉字段均有默认值，兼容既有构造调用。

### 共享详情解析

- `VisualFactory.visual()`、`measure()`、`update_measurements()` 和 `export_document()` 接受可选的 `detail_page_resolver`，可传入 `engine.resolve_detail_page`。

- 解析函数接收节点 ID，返回实际归属节点及详情页 ID；根节点和子导图入口据此展示共享详情，普通主题仍取自身引用。

- 省略参数保持原有行为；具体页面 ID 不进入视觉缓存，单页快照、编辑草稿、拖动影像和三种图形导出可共用同一套图标几何。

- 增量测量的变化节点列表必须包含共享详情变化影响的页内别名，避免复用旧宽度。

- 解析只读，不向节点快照写入借用的页面引用。
