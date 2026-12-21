"""文档完整性与数值校验；校验失败只报告错误，不修补原始输入。"""

import hashlib
import json
import math
from collections import Counter
from typing import Any

from .attachments import BINARY_MEDIA_TYPE, FileAttachment
from .branch_styles import get_branch_style
from .config import LayoutConfig
from .errors import MindMapError
from .markdown import MARKDOWN_PAGE_TYPE, markdown_images
from .models import (
    SVG_MEDIA_TYPE,
    Asset,
    InspirationArea,
    MindMapForestView,
    MindMapPage,
    Theme,
    graph_image_ids,
    node_asset_ids,
)
from .node_pages import GRAPH_PAGE_TYPE, graph_members, graph_page_id, validate_extension_pages

MIN_FIXED_WIDTH = 40
MAX_FIXED_WIDTH = 1200


def validate_document(document, *, page_only=False) -> None:
    """验证树、引用、数值和资源。失败时抛出 MindMapError，不修补损坏输入。"""
    forest = isinstance(document, MindMapForestView)
    if not forest and (document.root_id not in document.nodes or not document.nodes):
        raise MindMapError("文档缺少有效根节点")
    if not isinstance(document.submaps, dict):
        raise MindMapError("子导图表必须为对象")
    if not isinstance(document.detail_pages, dict):
        raise MindMapError("详情页表必须为对象")
    if document.submaps.keys() & document.detail_pages.keys():
        raise MindMapError("不同类型的页面不能共用标识")
    if not isinstance(document.layout, LayoutConfig):
        raise MindMapError("布局配置必须为 LayoutConfig")
    document.layout.validate()
    seen: set[str] = set()
    pages: set[str] = set()
    # 普通后代继承页标识；附属页进入新上下文。引用边不入栈，等真实的页面根
    # 全部确认后再校验目标，避免把引用当成所有权或靠遍历顺序判断目标是否存在。
    roots = list(document.root_ids)
    if not page_only:
        validate_inspiration(document)
        roots.extend(document.inspiration.root_ids)
    elif forest:
        validate_inspiration(document)
    root_pages = dict.fromkeys(roots, document.inspiration.id)
    if not forest:
        root_pages[document.root_id] = None
    in_detail_view = page_only and getattr(document, "kind", "main") == "detail"
    references = []
    stack = [(root, root_pages[root]) for root in roots]
    while stack:
        node_id, page_id = stack.pop()
        if node_id in seen:
            raise MindMapError("节点树包含循环或重复父节点")
        if node_id not in document.nodes:
            raise MindMapError(f"子节点引用不存在：{node_id}")
        seen.add(node_id)
        node = document.nodes[node_id]
        validate_node(document, node_id, node, json_data=False)
        if (in_detail_view or page_id in document.detail_pages) and (node.submap_id or node.detail_page_id):
            raise MindMapError("详情页内不能拥有详情页或子导图")
        if node.page_reference_root_id is not None:
            if page_only:
                if node_id in root_pages:
                    raise MindMapError("根节点不能引用页面")
            else:
                references.append((node_id, node.page_reference_root_id, page_id))
        stack.extend((child, page_id) for child in reversed(node.children))
        if not page_only:
            members = _validate_graph_members(document, node)
            if members and page_id in document.detail_pages:
                raise MindMapError("详情页中的旧图不能拥有图节点附页")
            stack.extend((key, graph_page_id(node_id)) for key in reversed(members))
            for kind, owned_id, table in (("submap", node.submap_id, document.submaps),
                                          ("detail", node.detail_page_id, document.detail_pages)):
                if not owned_id:
                    continue
                page = table.get(owned_id)
                if not isinstance(page, MindMapPage) or page.id != owned_id or page.owner_id != node_id:
                    raise MindMapError("页面引用不存在或页面归属无效")
                if page.id in pages:
                    raise MindMapError("页面包含循环或重复入口")
                pages.add(page.id)
                validate_page(document, page, kind=kind)
                root_pages[page.root_id] = page.id
                stack.append((page.root_id, page.id))
    if seen != set(document.nodes):
        raise MindMapError("文档包含未连接到根节点的节点")
    if not page_only and pages != set(document.submaps) | set(document.detail_pages):
        raise MindMapError("文档包含没有入口的子导图或详情页")
    for node_id, target_root_id, page_id in references:
        validate_page_reference(node_id, target_root_id, page_id, root_pages, document.inspiration.id)
    for key, asset in document.assets.items():
        validate_asset(key, asset)
    if (
        not isinstance(document.theme.palette, list)
        or not document.theme.palette
        or not all(isinstance(x, str) and x for x in document.theme.palette)
    ):
        raise MindMapError("主题分支配色不能为空")
    if not all(
        isinstance(getattr(document.theme, key), str) and getattr(document.theme, key)
        for key in ("name", "background", "node_background", "text", "border", "accent")
    ):
        raise MindMapError("主题名称及颜色必须为非空字符串")
    if not isinstance(document.metadata, dict):
        raise MindMapError("文档元数据必须为对象")
    try:
        json.dumps(
            [
                document.metadata,
                *[n.metadata for n in document.nodes.values()],
                *[n.style for n in document.nodes.values()],
                *[n.extension_pages for n in document.nodes.values()],
            ],
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise MindMapError("元数据与样式必须是有效的 JSON 数据") from exc


def validate_asset(key, asset):
    """校验图片和文件共用的资源记录；空字节只用于文件附件。"""
    if not isinstance(asset, Asset) or not isinstance(asset.data, bytes):
        raise MindMapError("资源数据必须为字节串")
    if key != asset.id or hashlib.sha256(asset.data).hexdigest() != key:
        raise MindMapError("资源内容与标识不匹配")
    if asset.is_image:
        if not asset.data:
            raise MindMapError("图片数据必须为非空字节串")
    elif asset.media_type != BINARY_MEDIA_TYPE:
        raise MindMapError("资源类型无效")


def validate_node(document, node_id, node, *, json_data=True):
    """校验单个实体，完整导入和受控差量提交共用同一套字段规则。"""
    if node.id != node_id or not isinstance(node_id, str) or not node_id:
        raise MindMapError("节点标识无效")
    if not all(isinstance(value, str) for value in (node.text, node.note, node.hyperlink)):
        raise MindMapError("节点文本、备注和链接必须为字符串")
    if not isinstance(node.children, list) or not all(isinstance(x, str) for x in node.children):
        raise MindMapError("子节点列表无效")
    if node.submap_id is not None:
        if not isinstance(node.submap_id, str) or not node.submap_id:
            raise MindMapError("子导图标识无效")
        if node.children:
            raise MindMapError("此节点已有子导图，请进入子导图添加内容")
    if node.detail_page_id is not None and (not isinstance(node.detail_page_id, str) or not node.detail_page_id):
        raise MindMapError("详情页标识无效")
    reference = node.page_reference_root_id
    if reference is not None and (not isinstance(reference, str) or not reference):
        raise MindMapError("引用页面的根节点标识无效")
    if not isinstance(node.expanded, bool) or node.direction not in (None, "left", "right"):
        raise MindMapError("节点展开状态或方向无效")
    if not isinstance(node.favorite, bool):
        raise MindMapError("节点收藏状态必须为布尔值")
    if node.task_checked is not None and not isinstance(node.task_checked, bool):
        raise MindMapError("节点任务状态必须为布尔值")
    if node.text_format not in ("plain", "markdown"):
        raise MindMapError("文本格式必须是 plain 或 markdown")
    for values in (node.tags, node.icons):
        if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
            raise MindMapError("标签和图标必须为字符串列表")
    if not isinstance(node.style, dict) or not isinstance(node.metadata, dict):
        raise MindMapError("节点样式和元数据必须为对象")
    validate_extension_pages(node.extension_pages)
    if node.is_image_node:
        if not node.image_id:
            raise MindMapError("纯图片节点必须拥有图片资源")
        if node.text:
            raise MindMapError("纯图片节点不能包含正文文字")
        if node.submap_id or node.detail_page_id or node.extension_pages:
            raise MindMapError("纯图片节点不能拥有详情页或子导图")
        if reference is not None:
            raise MindMapError("纯图片节点不能引用页面")
    get_branch_style(node.style)
    for key in ("font_size", "width", "border_width"):
        if key in node.style:
            positive_number(node.style[key], f"节点样式 {key}", allow_zero=key == "border_width")
    if "fixed_width" in node.style:
        validate_fixed_width(node.style["fixed_width"])
    for key in ("font_family", "text_color", "background", "border_color"):
        if key in node.style and not isinstance(node.style[key], str):
            raise MindMapError(f"节点样式 {key} 必须为字符串")
    for key in ("bold", "italic", "underline"):
        if key in node.style and not isinstance(node.style[key], bool):
            raise MindMapError(f"节点样式 {key} 必须为布尔值")
    positive_number(node.image_width, "图片宽度")
    if node.image_id is not None:
        image = document.assets.get(node.image_id)
        if image is None:
            raise MindMapError(f"图片资源缺失：{node.image_id}")
        if not isinstance(image, Asset) or not image.is_image:
            raise MindMapError("图片必须关联图片资源")
    if node.attachment is not None and not isinstance(node.attachment, FileAttachment):
        raise MindMapError("节点附件记录无效")
    for asset_id in markdown_images(node):
        image = document.assets.get(asset_id)
        if not isinstance(image, Asset) or not image.is_image:
            raise MindMapError(f"Markdown 图片资源缺失或类型无效：{asset_id}")
    for asset_id in graph_image_ids(node):
        image = document.assets.get(asset_id)
        if not isinstance(image, Asset) or image.media_type != SVG_MEDIA_TYPE:
            raise MindMapError(f"图节点的 SVG 图片资源缺失或类型无效：{asset_id}")
    for asset_id in node_asset_ids(node):
        if asset_id not in document.assets:
            raise MindMapError(f"附件资源缺失：{asset_id}")
    if json_data:
        try:
            json.dumps([node.metadata, node.style], allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise MindMapError("元数据与样式必须是有效的 JSON 数据") from exc


def validate_page_reference(node_id, target_root_id, page_id, root_pages, inspiration_id):
    """校验一个引用的来源及目标；root_pages 区分主导图的 None 和缺失标识。

    普通节点可引用其他页面，但不能引用灵感区、普通主题或当前页。此函数只读，
    完整导入和事务内校验共用；正文只读取一层，因为所有页面根都不能再设引用。
    """
    if node_id in root_pages:
        raise MindMapError("根节点不能引用页面")
    if (not isinstance(target_root_id, str) or target_root_id not in root_pages
            or root_pages[target_root_id] == inspiration_id):
        raise MindMapError("请选择本文件中有效的页面作为引用目标")
    if root_pages[target_root_id] == page_id:
        raise MindMapError("不能引用当前页")


def _validate_graph_members(document, node) -> dict[str, str]:
    """校验已解析的图绑定，返回供所有权遍历和事务验证使用的映射。

    图节点实体可以拥有页面，不能作为普通父节点或引用节点。完整遍历检查
    全局唯一归属，局部事务另用运行时索引检查归属是否一致。
    """
    record = node.extension_pages.get(GRAPH_PAGE_TYPE)
    members = graph_members(record)
    if record is not None:
        page_id = graph_page_id(node.id)
        if page_id == document.inspiration.id or page_id in document.submaps or page_id in document.detail_pages:
            raise MindMapError("不同类型的页面不能共用标识")
    if members:
        for entry in record["data"]["nodes"]:
            key = entry.get("document_node_id")
            if key is None:
                continue
            target = document.nodes.get(key)
            if (target is None or target.children or target.is_image_node or target.page_reference_root_id
                    or target.attachment is not None or target.task_checked is not None
                    or MARKDOWN_PAGE_TYPE in target.extension_pages
                    or target.text != entry["title"]):
                raise MindMapError("图节点的附页实体不存在或不一致")
    return members


def validate_page(document, page, *, kind=None):
    """校验单张页面的归属、名称和独立外观，不遍历它所拥有的下级页面。"""
    if not isinstance(page, MindMapPage):
        raise MindMapError("页面记录无效")
    if not all(isinstance(x, str) and x for x in (page.id, page.root_id, page.owner_id)):
        raise MindMapError("页面标识无效")
    if page.root_id not in document.nodes or page.owner_id not in document.nodes:
        raise MindMapError("页面根节点或入口不存在")
    owner = document.nodes[page.owner_id]
    kind = kind or document.page_kind(page.id)
    if kind == "submap" and (owner.submap_id != page.id or owner.children):
        raise MindMapError("子导图必须属于唯一叶子入口")
    if kind == "detail" and owner.detail_page_id != page.id:
        raise MindMapError("详情页必须属于唯一入口节点")
    if document.nodes[page.root_id].text != owner.text:
        raise MindMapError("页面根节点与入口名称不同步")
    if not isinstance(page.layout, LayoutConfig):
        raise MindMapError("布局配置必须为 LayoutConfig")
    page.layout.validate()
    if (not isinstance(page.theme, Theme) or not isinstance(page.theme.palette, list)
            or not page.theme.palette or not all(isinstance(x, str) and x for x in page.theme.palette)):
        raise MindMapError("主题分支配色不能为空")
    if not all(isinstance(getattr(page.theme, key), str) and getattr(page.theme, key)
               for key in ("name", "background", "node_background", "text", "border", "accent")):
        raise MindMapError("主题名称及颜色必须为非空字符串")


def validate_inspiration(document):
    """校验区域标识、根序与有限坐标，完整导入及区域事务共用。

    根必须存在且唯一，每个根恰有一份坐标；普通后代不得伪装成额外根。
    树间重复引用和页面归属循环由完整遍历继续校验。
    """
    area = document.inspiration
    if not isinstance(area, InspirationArea) or not isinstance(area.id, str) or not area.id:
        raise MindMapError("灵感区记录或标识无效")
    if area.id in document.submaps or area.id in document.detail_pages:
        raise MindMapError("灵感区不能与附属页面共用标识")
    if (not isinstance(area.root_ids, list) or not all(isinstance(key, str) for key in area.root_ids)
            or len(set(area.root_ids)) != len(area.root_ids)):
        raise MindMapError("灵感区根节点列表无效或重复")
    if any(key not in document.nodes for key in area.root_ids):
        raise MindMapError("灵感区根节点不存在")
    if not isinstance(area.positions, dict) or set(area.positions) != set(area.root_ids):
        raise MindMapError("灵感区坐标必须与根节点一一对应")
    for point in area.positions.values():
        if not isinstance(point, (tuple, list)) or len(point) != 2 or not all(finite(v) for v in point):
            raise MindMapError("灵感区坐标必须为两个有限数值")
    if not isinstance(area.layout, LayoutConfig):
        raise MindMapError("灵感区布局配置无效")
    area.layout.validate()
    theme = area.theme
    if (not isinstance(theme, Theme) or not isinstance(theme.palette, list) or not theme.palette
            or not all(isinstance(x, str) and x for x in theme.palette)
            or not all(isinstance(getattr(theme, key), str) and getattr(theme, key)
                       for key in ("name", "background", "node_background", "text", "border", "accent"))):
        raise MindMapError("灵感区主题无效")


def validate_changes(state, journal):
    """校验受控编辑产生的局部变化，保留完整导入的字段和资源规则。

    编辑器不允许外部直接改写子列表。变更父边仍校验引用、重复父级及循环；
    只沿新父链检查连接性，并复用已确认路径。资源引用数在成功提交后才更新。
    """
    document = state.document
    for key in journal.nodes:
        node = document.nodes.get(key)
        if node is None:
            continue
        validate_node(document, key, node)
        if key in state.graph_nodes and (node.children or node.is_image_node or node.page_reference_root_id
                                         or node.attachment is not None or node.task_checked is not None
                                         or MARKDOWN_PAGE_TYPE in node.extension_pages
                                         or key in state.parents or key in state.root_pages):
            raise MindMapError("图节点的文档归属无效")
        old = journal.nodes[key]
        graph = node.extension_pages.get(GRAPH_PAGE_TYPE)
        if graph is not None and (old is None or graph != old.extension_pages.get(GRAPH_PAGE_TYPE)):
            for member_id, local_id in _validate_graph_members(document, node).items():
                if (state.graph_nodes.get(member_id) != (key, local_id)
                        or member_id in state.parents or member_id in state.root_pages):
                    raise MindMapError("图节点的文档归属无效")
        if node.page_reference_root_id is not None:
            validate_page_reference(key, node.page_reference_root_id, state.page_id(key),
                                    state.root_pages, document.inspiration.id)
        if node.submap_id or node.detail_page_id:
            if document.page_kind(state.page_id(key)) == "detail":
                raise MindMapError("详情页内不能拥有详情页或子导图")
            for kind, page_id, table in (("submap", node.submap_id, document.submaps),
                                         ("detail", node.detail_page_id, document.detail_pages)):
                if not page_id:
                    continue
                page = table.get(page_id)
                if not isinstance(page, MindMapPage) or page.id != page_id or page.owner_id != key:
                    raise MindMapError("页面引用不存在或页面归属无效")
                validate_page(document, page, kind=kind)
        page_id = state.root_pages.get(key)
        if page_id is not None and page_id != document.inspiration.id:
            validate_page(document, document.page_record(page_id))
        if len(set(node.children)) != len(node.children):
            raise MindMapError("节点树包含循环或重复父节点")
        for child in node.children:
            if child not in document.nodes:
                raise MindMapError(f"子节点引用不存在：{child}")
            if state.parents.get(child) != key:
                raise MindMapError("节点树包含循环或重复父节点")
    verified = {document.root_id}
    for key in journal.parents:
        if key not in document.nodes or key in state.graph_nodes:
            continue
        path, seen = [], set()
        while key not in verified and key not in state.root_pages:
            if key in seen:
                raise MindMapError("节点树包含循环或重复父节点")
            seen.add(key)
            path.append(key)
            key = state.parents.get(key)
            if key is None or key not in document.nodes:
                raise MindMapError("文档包含未连接到根节点的节点")
        verified.update(path)
    for name in ("submaps", "detail_pages"):
        for key in getattr(journal, name):
            page = getattr(document, name).get(key)
            if page is not None:
                if page.id != key:
                    raise MindMapError("页面标识与记录不匹配")
                validate_page(document, page)
    if "inspiration" in journal.settings:
        validate_inspiration(document)
        for root in document.inspiration.root_ids:
            if root in state.parents or state.root_pages.get(root) != document.inspiration.id:
                raise MindMapError("灵感区根节点具有重复父级或归属")
    usage = Counter()
    for key, old in journal.nodes.items():
        node = document.nodes.get(key)
        if old is not None:
            usage.subtract(node_asset_ids(old))
        if node is not None:
            usage.update(node_asset_ids(node))
    candidates = set(usage) | set(journal.assets) | getattr(state, "unused_assets", set())
    for key in candidates:
        if state.asset_counts.get(key, 0) + usage[key] == 0 and key in document.assets:
            state.set_asset(key, None)
    for key in journal.assets:
        asset = document.assets.get(key)
        if asset is not None:
            validate_asset(key, asset)
    if journal.settings:
        if not isinstance(document.layout, LayoutConfig):
            raise MindMapError("布局配置必须为 LayoutConfig")
        document.layout.validate()
        theme = document.theme
        if (not isinstance(theme.palette, list) or not theme.palette
                or not all(isinstance(value, str) and value for value in theme.palette)):
            raise MindMapError("主题分支配色不能为空")
        if not all(isinstance(getattr(theme, key), str) and getattr(theme, key)
                   for key in ("name", "background", "node_background", "text", "border", "accent")):
            raise MindMapError("主题名称及颜色必须为非空字符串")
        if not isinstance(document.metadata, dict):
            raise MindMapError("文档元数据必须为对象")
        try:
            json.dumps(document.metadata, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise MindMapError("元数据与样式必须是有效的 JSON 数据") from exc


def finite(value: Any) -> bool:
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def positive_number(value: Any, name: str, *, allow_zero: bool = False) -> None:
    if not finite(value) or (value < 0 if allow_zero else value <= 0):
        raise MindMapError(f"{name}必须为{'非负' if allow_zero else '正'}有限数值")


def validate_fixed_width(value: object) -> None:
    """校验树节点或图节点给定的固定正文宽度，单位为逻辑像素。

    只接受位于共享范围内的有限数值。自动宽度由调用方省略字段表示，传入非法值时
    抛出 MindMapError。查询不改写节点或输入值，可在原生解码及引擎事务中使用。
    """
    if not finite(value) or not MIN_FIXED_WIDTH <= value <= MAX_FIXED_WIDTH:
        raise MindMapError(f"固定正文宽度必须在 {MIN_FIXED_WIDTH} 至 {MAX_FIXED_WIDTH} 之间")
