"""节点 Markdown 文档的持久化协议。核心只管理源文和资源引用，不依赖编辑器或 Qt。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .errors import MindMapError

if TYPE_CHECKING:
    from .models import Node

MARKDOWN_PAGE_TYPE = "markdown"
MARKDOWN_VERSION = 1
IMAGE_PREFIX = "mindmap-asset:"
_ASSET_ID = re.compile(r"[a-f0-9]{64}")


def empty_markdown() -> dict:
    """为一个节点建立独立空文档。标题树和阅读位置属于视图，不能保存到正文中。"""
    return {"source": "", "images": []}


def markdown_images(node: Node) -> tuple[str, ...]:
    """返回正文实际使用的图片标识，供增量校验、剪贴板、历史和保存共同使用。

    由编辑器按图片节点提取清单，同一资源在文内出现多次也只登记一次。
    不从源码中的普通文字、示例代码或外部链接推断引用。未开启文档的节点返回空元组。
    """
    record = node.extension_pages.get(MARKDOWN_PAGE_TYPE)
    if not record:
        return ()
    return tuple(record["data"].get("images", ()))


def validate_markdown(data: dict, version: int) -> None:
    """校验扩展记录及稳定图片标识。未知版本仍需保留资源清单，禁止静默丢失图片。"""
    ids = data.get("images", [])
    if (not isinstance(ids, list) or any(not isinstance(key, str) or not _ASSET_ID.fullmatch(key)
                                         for key in ids) or len(set(ids)) != len(ids)):
        raise MindMapError("Markdown 图片清单无效")
    if version == MARKDOWN_VERSION:
        if set(data) != {"source", "images"} or not isinstance(data["source"], str):
            raise MindMapError("Markdown 文档必须包含正文和图片清单")
        if any(IMAGE_PREFIX + key not in data["source"] for key in ids):
            raise MindMapError("Markdown 正文和图片清单不一致")
