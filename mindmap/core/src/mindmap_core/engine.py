"""拥有文档状态的编辑门面；使用组合协调操作、事务、历史和事件。"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass, field
from typing import Literal

from .branch_styles import BranchStyle
from .config import LayoutConfig
from .errors import MindMapError, OperationRejected
from .events import ChangeEvent, EventDispatcher
from .geometry import Point
from .history import HistoryManager
from .loading import ValidatedDocument
from .models import MindMapDocument, Node, PageSummary, PathEntry, Theme
from .node_pages import (
    GRAPH_PAGE_TYPE,
    NodePagesMixin,
    graph_page_id,
    parse_extension_page_id,
    parse_graph_page_id,
)
from .operations import DocumentEditor
from .tasks import TaskCommand, edit_tasks, refresh_task_parents
from .transactions import DocumentState, TransactionManager


@dataclass(frozen=True, slots=True)
class SaveSnapshot:
    """引擎生成的稳定保存版本，供受信任的只读编码器使用。

    document 与当前引擎共享未变化的实体，后续正式编辑采用写时复制，因此不会
    改写此版本。调用方不得修改其中的节点、资源或嵌套字段；需要可修改副本时应
    使用 engine.document。冻结外壳不代表文档被递归冻结。捕获与完成通知均应在
    引擎所属线程调用。后台进程接收用于编码的完整文档或受影响页面，保存凭据
    和活跃引擎留在所属线程。

    其余字段属于不透明保存凭据，调用方不得构造、替换或解释；只能将原对象交回
    生成它的引擎，或交给原生目录格式核对增量基准。凭据不写入导图文件，也不
    改变公开文档快照的深拷贝语义。
    """

    document: MindMapDocument
    _owner: object = field(repr=False)
    _generation: int = field(repr=False)
    _token: str = field(repr=False)


class MindMapEngine(NodePagesMixin):
    """所有修改的统一入口，读取返回独立快照。

    接口同步执行；GUI 宿主负责将调用切回 GUI 线程。before_operation 收到参数副本，
    返回 False 或抛出异常会取消操作；嵌套失败即使被捕获，最外层事务仍整体回滚。
    """

    def __init__(self, document: MindMapDocument | None = None, *, history_limit: int = 200):
        candidate = deepcopy(document if document is not None else MindMapDocument.new())
        candidate.validate()
        self._state = DocumentState(candidate)
        self._editor = DocumentEditor(self._state)
        self._history = HistoryManager(history_limit)
        self._events = EventDispatcher()
        self._transactions = TransactionManager(self._state, self._finalize, self._commit)
        self.before_operation: Callable[[str, dict], bool] | None = None
        self.revision = 0
        self.document_generation = 0
        self._previewing = False
        self._snapshot_owner = object()
        self._event_source_id: str | None = None

    @property
    def document(self) -> MindMapDocument:
        """返回可自由读取、序列化的快照，修改它不会绕过引擎历史。"""
        return deepcopy(self._state.document)

    @property
    def root_id(self) -> str:
        return self._state.document.root_id

    @property
    def node_count(self) -> int:
        """返回当前节点总数，包括折叠节点；查询不建立文档快照。

        供状态栏等只需要统计值的宿主使用，避免为读取一个整数复制整张导图。
        返回值不持有内部文档引用，不能绕过事务、历史或修改通知。
        """
        return len(self._state.document.nodes)

    @property
    def history_limit(self) -> int:
        return self._history.limit

    @property
    def can_undo(self) -> bool:
        return self._history.can_undo

    @property
    def can_redo(self) -> bool:
        return self._history.can_redo

    @property
    def is_dirty(self) -> bool:
        return self._history.is_dirty

    @property
    def undo_label(self) -> str:
        return self._history.undo_label

    def get_node(self, node_id: str) -> Node:
        """按标识查询原始节点快照；引用节点仍返回自己的正文，无效标识抛出 MindMapError。"""
        return deepcopy(self._editor.node(node_id))

    def parent_id(self, node_id: str) -> str | None:
        """返回父标识，根返回 None；不建立整图索引或快照，无效节点仍明确报错。"""
        self._editor.node(node_id)
        return self._state.parents.get(node_id)

    def node_page_id(self, node_id: str) -> str | None:
        """查询节点所在区域或页面，主导图返回 None，灵感区返回 inspiration_id。

        图节点须传已绑定的文档 ID，返回它所属图的页面 ID。树节点只沿普通父链
        读取索引。查询不跨附页入口，不复制或修改文档。
        无效节点抛出中文 MindMapError；同步调用，返回标识可跨快照使用。
        """
        self._editor.node(node_id)
        return self._state.page_id(node_id)

    def page_document(self, page_id: str | None = None, *,
                      inspiration_root_id: str | None = None) -> MindMapDocument:
        """返回独立的区域快照，供布局、渲染、面板和图形导出使用。

        page_id 省略或为 None 时读取主导图；灵感区标识返回可为空的
        MindMapForestView，以 root_ids 枚举游离树，附属页面继续返回单根快照。
        引用节点的正文及格式取目标页根。结果归调用方所有，不能作为整份文档保存；无效页面
        抛出 MindMapError。查询不产生历史或修改标记，仅在引擎所属线程同步调用。
        inspiration_root_id 指定灵感区中有效的游离根时，只复制这一棵普通树，
        展示根坐标归零，实际总览坐标保持不变；省略仍返回全部游离树。
        该参数用于其他页面或指定非游离根时抛出 MindMapError，结果不借用引擎实体。
        """
        try:
            return deepcopy(self._state.document.page_view(page_id, inspiration_root_id=inspiration_root_id))
        except KeyError as exc:
            raise MindMapError("导图页面不存在") from exc

    def page_summary(self, page_id: str | None, inspiration_root_id: str | None = None) -> PageSummary | None:
        """按稳定标识查询页面类型、当前标题和完整路径，失效目标返回 None。

        主导图使用 (None, None)，子导图及详情页只提供 page_id，独立想法必须
        同时指定灵感区标识及仍然独立的根节点。空灵感区、已删除页面、已归并的
        想法及不匹配的根参数均返回 None，不自动回退到其他页面。

        查询仅访问页面索引及目标的祖先链，不建立整图快照或遍历普通后代。
        返回摘要和路径项均不可变，不借用可写实体；在引擎所属线程同步调用，
        不修改文档、修订号、撤销历史或保存状态。
        """
        document = self._state.document
        if page_id is not None and not isinstance(page_id, str):
            return None
        owner_id = parse_graph_page_id(page_id)
        if owner_id is not None:
            owner = document.nodes.get(owner_id)
            if inspiration_root_id is not None or owner is None or GRAPH_PAGE_TYPE not in owner.extension_pages:
                return None
            entry = self._graph_path_entry(owner_id)
            path = self.node_path(owner_id)
            if owner_id in self._state.graph_nodes:
                path.pop()
            path.append(entry)
            return PageSummary(page_id, None, "graph", entry.text, tuple(path))
        target = parse_extension_page_id(page_id)
        if target is not None:
            node_id, type_id = target
            node = document.nodes.get(node_id)
            if inspiration_root_id is not None or node is None or type_id not in node.extension_pages:
                return None
            path = (*self.node_path(node_id), PathEntry(page_id, node_id, type_id, True))
            return PageSummary(page_id, None, "extension", document.display_node(node_id).text, path)
        if not document.has_page(page_id):
            return None
        kind = document.page_kind(page_id)
        if kind == "inspiration":
            if not isinstance(inspiration_root_id, str) or inspiration_root_id not in document.inspiration.root_ids:
                return None
            root = inspiration_root_id
        else:
            if inspiration_root_id is not None:
                return None
            root = document.page_record(page_id).root_id
        return PageSummary(page_id, inspiration_root_id, kind, document.display_node(root).text,
                           tuple(self.node_path(root)))

    def node_path(self, node_id: str) -> list[PathEntry]:
        """迭代构造全局祖先路径，入口与子图根合并，保留每一级页面根的跳转项。

        空页面的根也可能拥有子导图，此时相邻页面根虽然同名，仍分别保留，
        避免深层根节点链失去返回入口。所有关联均使用 ID，不能按标题去重。
        图节点附页的路径包含图页项；图页项用文档 ID 标识入口，局部 ID 只在
        画布定位时通过 graph_node_location 解析。
        """
        self._editor.node(node_id)
        result = []
        key = node_id
        while True:
            page_id = self._state.page_id(key)
            if (graph_owner := parse_graph_page_id(page_id)) is not None:
                entry = self._graph_path_entry(graph_owner)
                if not result:
                    result.append(PathEntry(page_id, key, self._state.document.display_node(key).text))
                result.insert(0, entry)
                key = graph_owner
                if key in self._state.graph_nodes:
                    continue
                # 图页项已经表达入口。仍保留入口所在的树页根和其他祖先。
                if key not in self._state.root_pages:
                    key = self._state.parents[key]
                continue
            page = self._state.document.page_record(page_id)
            if page_id == self.inspiration_id:
                local = []
                while True:
                    local.append(PathEntry(page_id, key, self._state.document.display_node(key).text))
                    if key not in self._state.parents:
                        break
                    key = self._state.parents[key]
                return [PathEntry(page_id, None, "灵感区", True), *reversed(local), *result]
            local = []
            while True:
                node = self._state.document.display_node(key)
                local.append(PathEntry(page_id, key, node.text, key == page.root_id))
                if key == page.root_id:
                    break
                key = self._state.parents[key]
            result[0:0] = list(reversed(local))
            if page_id is None:
                break
            owner = page.owner_id
            if owner in self._state.graph_nodes:
                key = owner
                continue
            parent_page = self._state.page(owner)
            key = (owner if self._state.page_id(owner) == self.inspiration_id
                   or owner == parent_page.root_id else self._state.parents[owner])
        return result

    def _graph_path_entry(self, owner_id: str) -> PathEntry:
        """用文档入口 ID 构造可点击图页项，标题取当前显示文字。"""
        return PathEntry(graph_page_id(owner_id), owner_id,
                         f"{self._state.document.display_node(owner_id).text} · 图", True)

    @property
    def inspiration_id(self) -> str:
        """读取当前文档灵感区的稳定页面标识，不复制文档或产生历史。"""
        return self._state.document.inspiration.id

    def inspiration_items(self) -> tuple[tuple[str, str, int], ...]:
        """按游离根顺序返回侧栏摘要，每项为（根标识、原始标题、普通后代数量）。

        不包含根本身或附属页面内部节点，不复制实体及图片字节，不借用可变容器。
        空区返回空元组；查询不修改文档、历史或保存标记。仅在引擎所属线程读取，
        返回的不可变快照可由界面保存，后续编辑不会改变其中的旧标题和计数。
        """
        document = self._state.document
        return tuple((root, document.nodes[root].text, len(document.descendants(root)) - 1)
                     for root in document.inspiration.root_ids)

    def add_inspiration(self, text="新想法", *, position) -> str:
        """创建游离根并返回稳定节点 ID，普通后代及附属页面能力沿用普通节点。

        text 保存新想法的 Markdown 源码，position 是两个有限数值组成的逻辑像素
        坐标。非法文本或坐标抛出 MindMapError，失败完整回滚。成功只提交一次历史。
        只在引擎所属线程同步调用。返回标识可跨快照保存，实体归文档管理。
        """
        return self._execute("add_inspiration", self._editor.add_inspiration,
                             text=text, position=position)

    def set_inspiration_positions(self, positions) -> None:
        """原子调整游离根位置；映射键为有效根 ID，值为有限二维逻辑坐标。

        不调整普通后代，不改变根序；相同坐标不产生历史。失效根、子节点或非法
        坐标抛出 MindMapError 并回滚；一次多根调整只产生一条历史。同步接口，
        不持有传入映射，也不允许调用方直接改写文档借用记录。
        """
        self._execute("set_inspiration_positions", self._editor.set_inspiration_positions,
                      positions=positions)

    def move_to_inspiration(self, node_ids, *, positions) -> list[str]:
        """把同页选中分支无损移出并返回去重后的分支根，详情页内部不接受移动。

        positions 必须恰好覆盖排除祖先重复选择后的每个根；普通页根禁止移出。
        节点、图片及全部附属页标识保持不变，坐标与归属共同进入一次历史。
        非法目标或坐标抛出 MindMapError，完整回滚；仅限引擎所属线程同步调用。
        """
        return self._execute("move_to_inspiration", self._editor.move_to_inspiration,
                             node_ids=list(node_ids), positions=positions)

    def attach_inspirations(self, node_ids, parent_id) -> None:
        """把灵感区分支追加到主导图或子导图父主题，保留所有内容及稳定标识。

        目标必须能接普通子节点，不能位于源分支拥有的普通后代或附属页面中。
        非法来源、页面根约束或归属循环抛出 MindMapError，整个操作回滚。
        成功只提交一次历史，父主题自动展开；同步调用，不依赖 GUI 或剪贴板。
        """
        self._execute("attach_inspirations", self._editor.attach_inspirations,
                      node_ids=list(node_ids), parent_id=parent_id)

    def group_inspirations(self, node_ids, text="新主题", *, position) -> str:
        """新建共同游离父主题，按原树序组合选中分支，返回新父主题 ID。

        来源必须都在灵感区；重复及祖先后代选择只保留最上层分支。position 为
        新父主题的有限二维逻辑坐标，失败抛出 MindMapError 并完整回滚。
        创建与组合只产生一条历史，后续改名另记历史；仅限所属引擎线程同步调用。
        """
        return self._execute("group_inspirations", self._editor.group_inspirations,
                             node_ids=list(node_ids), text=text, position=position)

    def create_submap(self, node_id: str) -> str:
        """为普通叶子节点创建独立子导图并返回页面 ID，实际进入由界面负责。

        node_id 必须存在，且不为纯图片、详情页内节点，也不能已有普通子节点或
        子导图；失败抛出 MindMapError，不留下部分修改。页面和入口共用一次历史。
        接口不依赖 Qt，仅在引擎所属线程同步调用；标识可跨快照保存，页面由文档管理。
        """
        return self._execute("create_submap", self._editor.create_submap, node_id=node_id)

    def remove_submap(self, node_id: str) -> None:
        """删除入口拥有的全部子导图，一次撤销可完整恢复，入口节点保持原位。"""
        self._execute("remove_submap", self._editor.remove_submap, node_id=node_id)

    def convert_descendants_to_submap(self, node_id: str) -> str:
        """将普通后代原地迁入同名子导图，返回新增页面的稳定 ID。

        node_id 必须有普通子节点、没有子导图，且不是纯图片或详情页内节点；
        主图根、子图根和灵感区节点均可使用。后代标识、顺序及附属内容保持不变，
        新页复制来源页的布局和主题。失败抛出中文 MindMapError 并整体回滚；
        成功只产生一次历史，导航由界面负责。仅在引擎所属线程同步调用。
        """
        return self._execute("convert_descendants_to_submap", self._editor.convert_descendants_to_submap,
                             node_id=node_id)

    def convert_submap_to_descendants(self, node_id: str) -> None:
        """将入口拥有的当前一层子导图接回普通后代，成功返回 None。

        node_id 必须拥有子导图，否则抛出中文 MindMapError。重复包装根会移除，
        根已收藏或具有独立属性、附属页面时作为普通子节点保留；更深层页面及其收藏不变。
        入口展开，后代使用入口所在页的配置。页面、父引用及该页收藏共用一次
        可撤销事务，失败不留部分修改；不导航，仅在引擎所属线程同步调用。
        """
        self._execute("convert_submap_to_descendants", self._editor.convert_submap_to_descendants,
                      node_id=node_id)

    def favorite_submaps(self, *, order: Literal["recent", "document"] = "recent") -> tuple[PathEntry, ...]:
        """只读返回子导图根路径项，默认按最近收藏在前，不建立整份文档快照。

        返回元组中的 PathEntry 均为独立、不可变的页面描述，包含页面 ID、根节点
        ID 和当前名称；完整页面路径可再通过 node_path(entry.node_id) 查询。
        order="document" 按原导图的分支先序排列，祖先页在后代页之前；主导图
        分支先于灵感区，灵感区按游离根及普通分支的原顺序排列。只沿收藏项的
        祖先链读取父索引和相关兄弟列表，不扫描无关后代，也不改变收藏存储顺序。
        不支持的 order 抛出中文 ValueError；接口应在引擎所属线程同步调用。
        缺少收藏元数据时返回空元组，忽略旧程序删除页面后遗留的无效引用；
        查询不会修补文件、发送事件或增加撤销记录。
        """
        if order not in ("recent", "document"):
            raise ValueError("收藏排序必须为 recent 或 document")
        document = self._state.document
        favorites = self._editor.favorite_submap_ids()
        if order == "document" and len(favorites) > 1:
            # 同一父级的孩子序号仅在本次查询中建立一次；宽兄弟列表不会因多个
            # 收藏项反复线性查找，也无需长期缓存及额外的索引失效机制。
            sibling_rows = {}

            def document_key(page_id):
                """迭代跨越页内父链与子导图入口，以整数路径比较原始分支顺序。"""
                key = document.submaps[page_id].root_id
                steps = []
                while True:
                    parent = self._state.parents.get(key)
                    if parent is not None:
                        if parent not in sibling_rows:
                            sibling_rows[parent] = {
                                child: row for row, child in enumerate(document.nodes[parent].children)
                            }
                        steps.append(sibling_rows[parent][key])
                        key = parent
                        continue
                    region = self._state.root_pages[key]
                    if region is None:
                        return (0, *reversed(steps))
                    if region == document.inspiration.id:
                        # None 专门代表游离根列表，不把区域 ID 混入节点 ID 缓存；
                        # 两类标识属于不同命名空间，合法文档中允许文字相同。
                        if None not in sibling_rows:
                            sibling_rows[None] = {
                                root: row for row, root in enumerate(document.inspiration.root_ids)
                            }
                        return (1, sibling_rows[None][key], *reversed(steps))
                    # 页面根和入口是两个稳定节点。保留这一层负序号边，既可区分
                    # 连续根节点子导图，也使祖先页面的路径严格成为后代的前缀。
                    steps.append(-1)
                    key = document.submaps[region].owner_id
                    while (location := self._state.graph_nodes.get(key)) is not None:
                        graph_owner, local_id = location
                        cache_key = graph_page_id(graph_owner), "graph"
                        if cache_key not in sibling_rows:
                            sibling_rows[cache_key] = {
                                entry.id: row for row, entry in enumerate(self.node_graph(graph_owner).nodes)
                            }
                        steps.extend((sibling_rows[cache_key][local_id], -2))
                        key = graph_owner

            favorites = sorted(favorites, key=document_key)
        return tuple(PathEntry(key, document.submaps[key].root_id,
                               document.nodes[document.submaps[key].root_id].text, True)
                     for key in favorites)

    def is_submap_favorite(self, page_id: str) -> bool:
        """查询指定子导图是否已收藏，不修改文档或历史。

        page_id 使用稳定页面标识；主导图、详情页、不存在的标识及非字符串输入
        均返回 False。返回值只反映当前提交状态，不包含界面尚未提交的输入。
        """
        return isinstance(page_id, str) and page_id in self._editor.favorite_submap_ids()

    def set_submap_favorite(self, page_id: str, favorite: bool) -> None:
        """设置子导图收藏状态，返回 None，实际变化纳入一次事务及统一撤销历史。

        page_id 必须是当前文档内有效的子导图 ID，favorite 必须为布尔值；主导图、
        详情页、失效标识或错误参数均抛出 MindMapError，失败时不改变任何内容。
        新收藏置于列表首位，重复设置不改变顺序、不发送修改事件。取消后再次
        收藏按新的收藏时间排序。只读、输入法及草稿提交由 GUI 宿主在调用前检查。
        """
        self._execute("set_submap_favorite", self._editor.set_submap_favorite,
                      page_id=page_id, favorite=favorite)

    def resolve_detail_page(self, node_id: str) -> tuple[str, str | None]:
        """解析节点可操作的共享详情，返回（实际归属节点 ID，详情页 ID 或 None）。

        node_id 必须存在，失效标识抛出中文 MindMapError。入口与其子导图根，
        包括连续下钻的根节点，共用关联链中已有的详情；普通子主题不会继承。
        无详情时返回最外层入口，新增页面将归属该节点。旧数据存在多张独立
        详情时，查询节点自己的详情优先，否则使用从外到内的首张详情，保留
        其他页面及归属。详情页内节点不会沿详情归属关系继续解析。

        本接口只读运行时索引，不复制整份文档、不改历史或修改标记，也不发送
        事件。仅在引擎所属线程同步调用；返回值为独立的稳定标识，可跨快照保存。
        """
        return self._editor.resolve_detail_page(node_id)

    def create_detail_page(self, node_id: str) -> str:
        """为主图或子导图节点创建详情页并返回页面 ID；详情页内调用会原子失败。

        node_id 必须存在且不是纯图片节点，不限制普通子节点或已有子导图。入口
        及子导图根共用一张详情，归属由 resolve_detail_page 解析，已有详情时拒绝
        重复创建；初始样式、布局和主题取发起位置。非法目标抛出 MindMapError，不
        留下部分修改。页面切换由宿主负责，接口不依赖 Qt，仅在引擎所属线程同步调用，
        返回 ID 的生命周期由文档管理。
        """
        return self._execute("create_detail_page", self._editor.create_detail_page, node_id=node_id)

    def remove_detail_page(self, node_id: str) -> None:
        """删除解析后的共享详情，保留入口、普通分支与子导图，可一次撤销恢复。

        node_id 可以是入口或其子导图根；实际删除 resolve_detail_page 返回的
        页面及全部内容。目标不存在或没有详情时抛出 MindMapError，不留下部分
        修改。仅在引擎所属线程同步调用；成功返回 None，历史与资源由引擎管理。
        """
        self._execute("remove_detail_page", self._editor.remove_detail_page, node_id=node_id)

    def set_page_reference(self, node_id: str, target_root_id: str | None) -> None:
        """为普通文字节点设置另一张本文件页面的引用，传入 None 解除引用。

        目标使用页面根节点 ID（主导图也有根 ID），不能传页面名、当前页或灵感区。
        该操作保留节点原文、格式和所属分支，设置、换绑、解除均支持一次撤销。
        无效来源或目标抛出中文 MindMapError，失败不写入历史；请在引擎所属线程调用。
        """
        self._execute("set_page_reference", self._editor.set_page_reference,
                      node_id=node_id, target_root_id=target_root_id)

    def resolve_page_reference(self, node_id: str) -> PathEntry | None:
        """查询引用指向的根路径项，无引用返回 None，无效节点抛出 MindMapError。

        返回项不可变，page_id 为 None 时表示主导图，node_id 始终是目标根的 ID。
        只查当前文档节点和根索引，不遍历页面，不修改文档或历史。
        """
        target = self._editor.node(node_id).page_reference_root_id
        page_id = self._state.root_pages.get(target, self.inspiration_id)
        if target is None or page_id == self.inspiration_id:
            return None
        return PathEntry(page_id, target, self._editor.node(target).text, True)

    def page_reference_sources(self, target_root_id: str) -> frozenset[str]:
        """返回已提交且引用此页根的节点 ID，供视图按变化刷新正文。

        应在提交通知中或事务外调用。结果不借用引擎索引；无来源时返回空集合，
        不枚举整张文档，查找开销只与该目标的引用数有关。
        """
        return frozenset(self._state.reference_sources.get(target_root_id, ()))

    def subscribe(self, callback: Callable[[ChangeEvent], None]) -> Callable[[], None]:
        """订阅已提交状态并返回取消函数，监听器异常不会撤销提交。

        变化集只包含变化实体，可按事件方向更新独立读模型；不要为每次通知
        再读取 document。重入产生的新事件排队分发，所有订阅者按修订号接收。
        """
        return self._events.subscribe(callback)

    def _notify(self, operation: str, ids=(), kind="change", *, changes=None, forward=True) -> None:
        self.revision += 1
        self._events.publish(ChangeEvent(operation, tuple(ids), self.revision, kind, changes, forward,
                                        self._event_source_id))

    @contextmanager
    def event_source(self, source_id: str | None) -> Iterator[None]:
        """为同步作用域内发出的事件标记交互来源，不修改文档或撤销历史。

        source_id 是宿主自定的非空视图标识，None 表示未指定来源；非法参数抛出
        ValueError。允许嵌套，正常退出或异常退出均恢复外层来源。标识在事件创建时
        捕获，因此重入排队通知也保留实际来源；撤销使用本次触发者而非原编辑者。
        仅在引擎所属线程同步使用；异步任务应在实际提交时重新进入作用域。
        """
        if source_id is not None and (not isinstance(source_id, str) or not source_id):
            raise ValueError("事件来源必须为非空字符串或 None")
        previous = self._event_source_id
        self._event_source_id = source_id
        try:
            yield
        finally:
            self._event_source_id = previous

    def _guard(self, name: str, parameters: dict) -> None:
        if self._previewing:
            return
        try:
            if self.before_operation and self.before_operation(name, deepcopy(parameters)) is False:
                raise OperationRejected(f"操作已被前置钩子取消：{name}")
        except Exception:
            self._transactions.abort()
            raise

    @contextmanager
    def transaction(self, label: str = "批量操作") -> Iterator[None]:
        """将多次修改合并为一条历史；任一嵌套操作失败则恢复事务入口状态。"""
        with self._transactions.transaction(label):
            yield

    @contextmanager
    def preview_operation(self) -> Iterator[tuple[MindMapDocument, Collection[str]]]:
        """同步试算引擎操作，退出时始终回滚；禁止嵌套进入已有事务。

        上下文返回候选文档和随操作更新的只读变化节点集合。修改只能通过当前
        引擎的编辑方法执行，禁止直接改写候选文档。候选只允许在作用域内读取，
        不得保存引用、传给不受信任扩展、处理事件循环或跨线程使用。

        操作仍执行结构维护及提交校验，但不调用 before_operation、不记录历史、
        不发事件；正常退出和异常退出都恢复原文档及索引。嵌套进入、撤销、重做、
        替换文档及保存标记等冲突操作抛出 MindMapError。正式提交仍须重新执行
        操作及前置钩子，试算成功不代表获得正式修改授权。
        """
        self._require_idle("事务期间不能执行候选试算")
        self._previewing = True
        try:
            with self._transactions.transaction("布局试算", rollback_only=True):
                yield self._state.document, self._state.journal.nodes.keys()
        finally:
            self._previewing = False

    def _execute(self, name: str, action: Callable, **parameters):
        self._guard(name, parameters)
        with self.transaction(name):
            journal = self._state.journal
            if not journal.has_origin:
                key = parameters.get("node_id") or parameters.get("parent_id") or parameters.get("target_id")
                ids = parameters.get("node_ids")
                key = key or (ids[0] if ids else None)
                journal.page_id = parameters.get("page_id") if "page_id" in parameters else (
                    self._state.page_id(key) if key is not None else None)
                if key is None and name in ("add_inspiration", "set_inspiration_positions"):
                    journal.page_id = self.inspiration_id
                journal.has_origin = True
            return action(**parameters)

    def _finalize(self, journal) -> None:
        # 结构由受控编辑器维护；变化实体复用导入字段校验，资源按引用差量清理。
        from .validation import validate_changes

        # 页面删除与收藏清理共享同一条差量历史；只检查本次变化的页面，避免局部
        # 编辑扫描整份文件。撤销时元数据和页面同时恢复，收藏顺序也保持原样。
        removed = {key for key in journal.submaps if key not in self._state.document.submaps}
        if removed:
            self._editor.prune_submap_favorites(removed)
        self._editor.prune_page_references(journal)
        refresh_task_parents(journal)
        validate_changes(self._state, journal)

    def _commit(self, delta, label: str) -> None:
        if not delta.empty:
            self._state.update_indexes(delta, parents=False)
            self._history.record(delta, label)
            self._notify(label, delta.node_ids, changes=delta)

    def _require_idle(self, message: str) -> None:
        if self._transactions.depth:
            self._transactions.abort()
            raise MindMapError(message)

    def undo(self) -> bool:
        """撤销一次提交；空历史返回 False，事务期间禁止移动历史游标。"""
        self._require_idle("事务期间不能撤销")
        if not self.can_undo:
            return False
        self._guard("undo", {})
        entry = self._history.undo(self._state.document)
        self._state.update_indexes(entry.delta, forward=False)
        self._notify(entry.label, entry.delta.node_ids, "undo", changes=entry.delta, forward=False)
        return True

    def redo(self) -> bool:
        """重做一次提交，空重做分支返回 False。"""
        self._require_idle("事务期间不能重做")
        if not self.can_redo:
            return False
        self._guard("redo", {})
        entry = self._history.redo(self._state.document)
        self._state.update_indexes(entry.delta)
        self._notify(entry.label, entry.delta.node_ids, "redo", changes=entry.delta)
        return True

    def mark_saved(self) -> None:
        """文件完整写入后由宿主调用；撤销到此位置时恢复未修改状态。"""
        self._require_idle("事务提交前不能建立保存标记")
        self._history.mark_saved()
        self._notify("保存", kind="saved")

    def capture_save_snapshot(self) -> SaveSnapshot:
        """捕获正式版本及保存凭据，不改变历史或修改状态。

        引擎写入已统一采用实体写时复制，因此此处只复制字典和文档配置即可
        固定节点版本。后台编码器只能读取；公共 document 仍返回完整深拷贝。
        必须在引擎所属线程且没有活动事务时捕获，否则抛出 MindMapError。
        返回的 document 仅供受信任编码器读取，禁止修改；后台写入成功后将整个
        SaveSnapshot 交回 mark_saved_snapshot。写入失败不得标记保存成功。
        """
        self._require_idle("事务提交前不能取得保存快照")
        return SaveSnapshot(self.capture_read_snapshot(), self._snapshot_owner,
                            self.document_generation, self._history._state)

    def capture_read_snapshot(self) -> MindMapDocument:
        """为受信任的画布、面板和编码器捕获稳定的只读版本，不深拷贝所有节点。

        节点、资源及页面记录借用当前已提交实体；引擎后续写入采用写时复制，旧版本
        不会被正式编辑或历史重放改写。顶层集合及文档配置独立，订阅者可通过
        ChangeSet.apply 替换其中的实体以维护自己的读模型，但禁止修改借用实体及其
        嵌套字段。需要自由修改的独立副本时必须使用 document 属性或显式 deepcopy。

        只能在引擎所属线程且没有活动事务时同步调用，事务期间抛出 MindMapError。
        查询不发送事件、不改变修订号或历史，也不建立保存凭据；只读约定由受信任
        调用方遵守，返回对象不是递归冻结的公共可写文档。
        """
        self._require_idle("事务提交前不能取得只读快照")
        source = self._state.document
        document = copy(source)
        document.nodes, document.assets = source.nodes.copy(), source.assets.copy()
        document.submaps = source.submaps.copy()
        document.detail_pages = source.detail_pages.copy()
        document.layout, document.theme = deepcopy(source.layout), deepcopy(source.theme)
        document.metadata = deepcopy(source.metadata)
        document.inspiration = deepcopy(source.inspiration)
        return document

    def mark_saved_snapshot(self, snapshot: SaveSnapshot) -> bool:
        """标记实际写入的版本，期间的新编辑仍保持未保存。

        snapshot 必须由 capture_save_snapshot 取得；错误类型抛出 TypeError。
        其他引擎或替换文档之前的凭据返回 False，不改变保存位置、不发送事件。
        有效凭据返回 True 并发出 saved 事件；它标记捕获时的历史状态，因此只有
        当前历史游标与该版本一致时文档才变为干净。活动事务内禁止调用。
        """
        if not isinstance(snapshot, SaveSnapshot):
            raise TypeError("保存凭据必须为 SaveSnapshot")
        self._require_idle("事务提交前不能建立保存标记")
        if snapshot._owner is not self._snapshot_owner or snapshot._generation != self.document_generation:
            return False
        self._history.mark_saved(snapshot._token)
        self._notify("保存", kind="saved")
        return True

    def replace_document(self, document: MindMapDocument) -> None:
        """校验新快照后原子替换并清空历史；算法是否可用由宿主布局服务检查。"""
        self._replace_document(document, copy_input=True)

    def adopt_document(self, document: MindMapDocument, *, validation: ValidatedDocument | None = None) -> None:
        """接管调用方独占的新文档，完整校验后替换并清空历史，避免再次复制整图。

        仅用于受信任的原生读取流程：文档及其可变实体必须从未向其他拥有者发布，
        成功后调用方必须放弃修改及复用这些对象。需要继续持有可写来源时应使用
        replace_document；本接口不提供外部输入的别名隔离，也不把只读视图变成完整
        文档。结构校验、操作钩子、事务限制、修订号及 reset 通知与普通替换一致。
        失败时引擎保持原文档和历史，来源仍归调用方；所有调用在引擎所属线程执行。

        validation 可携带加载器产生的一次性完整校验结果，避免在只读预检后重复扫描。
        使用前必须保证候选从凭据生成后未被修改或交给扩展；凭据须对应同一文档，
        成功接管后失效。省略凭据仍执行完整校验，公共替换入口始终复制并重新校验。
        """
        self._replace_document(document, copy_input=False, validation=validation)

    def _replace_document(self, document, *, copy_input, validation=None):
        """两种所有权入口共用提交边界；完成校验及钩子检查前不改引擎状态。"""
        self._require_idle("事务期间不能替换文档")
        candidate = deepcopy(document) if copy_input else document
        if validation is None:
            candidate.validate()
        else:
            if type(validation) is not ValidatedDocument:
                raise TypeError("加载校验凭据必须为 ValidatedDocument")
            validation.require_document(candidate)
        self._guard("replace_document", {})
        if validation is not None:
            validation.consume(candidate)
        self._state.reset(candidate)
        self._history.reset()
        self.document_generation += 1
        self._notify("打开文档", candidate.nodes, "reset")

    def add_child(self, parent_id: str, text: str = "新节点", *, index: int | None = None) -> str:
        """添加子节点并返回新标识。text 保存 Markdown 源码，省略 index 时追加并展开父节点。"""
        return self._execute("add_child", self._editor.add_child, parent_id=parent_id, text=text, index=index)

    def add_sibling(self, node_id: str, text: str = "新节点", *, before: bool = False) -> str:
        """为有同级位置的节点添加同级并沿用方向提示，text 保存 Markdown 源码。"""
        return self._execute(
            "add_sibling", self._editor.add_sibling, node_id=node_id, text=text, before=before
        )

    def insert_parent(self, node_id: str, text: str = "父节点") -> str:
        """插入一级父节点，text 保存 Markdown 源码，保留原节点及其后代标识。"""
        return self._execute("insert_parent", self._editor.insert_parent, node_id=node_id, text=text)

    def update_node(self, node_id: str, **patch) -> None:
        """更新节点内容、样式或元数据；结构和引用由专用接口修改。

        引用节点的正文和格式取目标页根，请修改目标根或先解除引用。其他属性仍可
        通过本接口修改，失败抛出 MindMapError 且不会部分提交。
        设置 style 时传入完整样式对象。fixed_width 以逻辑像素表示固定正文宽度，
        允许 40 至 1200，省略则启用自动宽度。自动宽度可由 width 指定换行上限。
        """

        def action(node_id, patch):
            self._editor.update_node(node_id, **patch)

        self._execute("update_node", action, node_id=node_id, patch=patch)

    def set_branch_style(self, node_ids, kind: BranchStyle | str | None, *, scope: str = "subtree") -> None:
        """批量设置主题发出的连接线，一次调用只产生一条可撤销记录。

        subtree 更新所有后代（含叶节点及折叠节点），level 只更新指定主题；
        None 恢复原始曲线。与普通更新共用前置钩子、事务回滚和保存标记。
        """
        self._execute(
            "set_branch_style", self._editor.set_branch_style, node_ids=list(node_ids), kind=kind, scope=scope
        )

    def remove_nodes(self, node_ids) -> None:
        """删除选中子树；重复或被选中祖先覆盖的条目只处理一次。"""
        self._execute("remove_nodes", self._editor.remove_nodes, node_ids=list(node_ids))

    def move_nodes(self, node_ids, target_id: str, position: str = "inside") -> None:
        """按先序移动子树；位置支持 inside、before、after，禁止形成循环。"""
        self._execute(
            "move_nodes",
            self._editor.move_nodes,
            node_ids=list(node_ids),
            target_id=target_id,
            position=position,
        )

    def move_up(self, node_id: str, *, down: bool = False) -> None:
        """调整同级顺序；内部结构移动仍通过引擎，保留嵌套钩子和失败语义。"""

        def action(node_id, down):
            self._editor.node(node_id)
            parent = self._state.parents.get(node_id)
            if parent is None:
                raise MindMapError("根节点不能调整同级顺序")
            siblings = self._editor.node(parent).children
            index = siblings.index(node_id) + (1 if down else -1)
            if 0 <= index < len(siblings):
                self.move_nodes([node_id], siblings[index], "after" if down else "before")

        self._execute("move_up", action, node_id=node_id, down=down)

    def set_expanded(self, node_id: str, expanded: bool, *, recursive: bool = False) -> None:
        """设置折叠状态；递归修改整棵子树也只产生一条历史。"""
        self._execute(
            "set_expanded", self._editor.set_expanded, node_id=node_id, expanded=expanded, recursive=recursive
        )

    def set_layout(self, config: LayoutConfig, *, page_id: str | None = None) -> None:
        """保存独立布局配置；核心仅校验结构，宿主在界面使用前校验具体算法。"""

        def action(config, page_id):
            if page_id is None:
                self._state.set_setting("layout", config)
            else:
                page = deepcopy(self._state.document.page_record(page_id))
                page.layout = deepcopy(config)
                if page_id == self.inspiration_id:
                    self._state.set_setting("inspiration", page)
                else:
                    self._state.set_page(page_id, page)

        self._execute("set_layout", action, config=config, page_id=page_id)

    def set_theme(self, theme: Theme, *, page_id: str | None = None) -> None:
        """保存主题副本，避免多个文档共享可变主题。"""

        def action(theme, page_id):
            if page_id is None:
                self._state.set_setting("theme", theme)
            else:
                page = deepcopy(self._state.document.page_record(page_id))
                page.theme = deepcopy(theme)
                if page_id == self.inspiration_id:
                    self._state.set_setting("inspiration", page)
                else:
                    self._state.set_page(page_id, page)

        self._execute("set_theme", action, theme=theme, page_id=page_id)

    def add_image_child(self, parent_id: str, data: bytes, media_type: str = "image/png", *, width: float) -> str:
        """原子追加纯图片子节点并返回新节点 ID，整个创建只产生一条历史。

        parent_id 是允许普通子节点的父节点，data 为独立图片字节，media_type 为
        图片 MIME，width 为有限正数的逻辑显示宽度；Qt 调用方须先验证可解码性，
        默认传入原图像素宽度。父节点会展开，新节点正文为空且不拥有附属页面。
        无效父节点、子导图入口、空资源或非法宽度抛出 MindMapError，失败不保留
        节点、资源或历史。资源复用和撤销清理沿用 attach_image 的内容哈希规则。
        本接口不依赖 Qt，仅在引擎所属线程同步调用；返回 ID 可跨快照保存，实体
        生命周期由文档及历史管理，外部不得持有可写实体引用。
        """
        return self._execute(
            "add_image_child", self._editor.add_image_child,
            parent_id=parent_id, data=data, media_type=media_type, width=width,
        )

    def attach_image(self, node_id: str, data: bytes, media_type: str = "image/png", *, width=160) -> str:
        """导入并关联图片；相同字节按内容哈希去重，关联和清理一并进入历史。"""
        return self._execute(
            "attach_image",
            self._editor.attach_image,
            node_id=node_id,
            data=data,
            media_type=media_type,
            width=width,
        )

    def add_graph_image_node(
        self, graph_owner_id: str, source_id: str, data: bytes, *, width: float, position: Point | None = None,
    ) -> str:
        """在起点的直接父层原子创建 SVG 图片和入边，返回新节点的局部标识。

        source_id 是落点的局部标识，position 是可选的场景逻辑坐标。界面调用方负责
        先校验 SVG 内容。整次创建只记录一次历史，资源与图一起保存和撤销。
        """
        page_id = graph_page_id(graph_owner_id) if isinstance(graph_owner_id, str) and graph_owner_id else None
        return self._execute(
            "add_graph_image_node", self._editor.add_graph_image_node, page_id=page_id,
            graph_owner_id=graph_owner_id, source_id=source_id, data=data, width=width, position=position,
        )

    def set_node_attachment(
        self, node_id: str, file: tuple[str, bytes] | None, *, graph_owner_id: str | None = None,
    ) -> None:
        """设置单个文件附件，传入 None 移除，资源更新和清理同属一次事务。

        file 为文件名和完整字节。树节点使用文档标识，图节点指定所属节点及图内局部标识。
        """
        origin = {}
        if graph_owner_id is not None:
            origin["page_id"] = (graph_page_id(graph_owner_id)
                                 if isinstance(graph_owner_id, str) and graph_owner_id else None)
        self._execute("set_node_attachment", self._editor.set_node_attachment, node_id=node_id, file=file,
                      graph_owner_id=graph_owner_id, **origin)

    def set_node_favorite(self, node_id: str, favorite: bool, *, graph_owner_id: str | None = None) -> None:
        """设置节点收藏状态，供画布菜单及独立宿主在引擎所属线程调用。

        树节点传入文档内的节点 ID。图节点传入图内局部 ID，并通过 graph_owner_id
        指定拥有该图页的文档节点。同名节点及不同图的相同局部 ID 各自独立。
        favorite 必须为布尔值。标识无效或前置检查拒绝时抛出 MindMapError，
        文档和历史保持原状。成功返回 None，重复设置同一状态不产生记录；
        实际变更与所属页面一并进入撤销历史和保存快照。
        """
        if not isinstance(node_id, str) or not node_id:
            raise MindMapError("节点标识无效")
        if not isinstance(favorite, bool):
            raise MindMapError("节点收藏状态必须为布尔值")
        origin = {}
        if graph_owner_id is not None:
            if not isinstance(graph_owner_id, str) or not graph_owner_id:
                raise MindMapError("图的所属节点标识无效")
            origin["page_id"] = graph_page_id(graph_owner_id)
        self._execute("set_node_favorite", self._editor.set_node_favorite, node_id=node_id, favorite=favorite,
                      graph_owner_id=graph_owner_id, **origin)

    def set_node_tasks(self, node_ids: Collection[str], command: TaskCommand, *,
                       graph_owner_id: str | None = None) -> None:
        """在引擎所属线程批量设置任务，整次操作及其联动只产生一条撤销记录。

        node_ids 是同页选区。树页传入文档节点 ID，图页同时传图内局部 ID 和
        graph_owner_id（所属图的入口 ID）。add 只将普通节点设为待办，remove
        只移除所选任务的复选框。check 和 uncheck 统一勾选或取消勾选，跳过
        普通节点。树形分支中连续的任务双向联动，图中分组和连线均不参与联动。
        无效命令、空选区、过期目标或跨页选择抛出 MindMapError。返回 None，
        没有实际变化时不增加历史。批量调用前复制选区，不保留调用方的容器。
        """
        if isinstance(node_ids, str) or not isinstance(node_ids, Collection) or not node_ids:
            raise MindMapError("请选择需要修改的节点")
        if any(not isinstance(key, str) or not key for key in node_ids):
            raise MindMapError("节点标识无效")
        origin = {}
        if graph_owner_id is not None:
            if not isinstance(graph_owner_id, str) or not graph_owner_id:
                raise MindMapError("图的所属节点标识无效")
            origin["page_id"] = graph_page_id(graph_owner_id)

        def apply(node_ids, command, graph_owner_id, page_id=None):
            edit_tasks(self._state, node_ids, command, graph_owner_id)

        self._execute("set_node_tasks", apply, node_ids=tuple(dict.fromkeys(node_ids)), command=command,
                      graph_owner_id=graph_owner_id, **origin)

    def copy_fragment(self, node_ids) -> MindMapDocument:
        """建立包含属性、资源和布局配置的独立剪贴板文档，不修改原文档。"""
        return self._editor.copy_fragment(node_ids)

    def paste_fragment(self, parent_id: str, fragment: MindMapDocument, *, include_pages: bool = True) -> list[str]:
        """验证并插入片段，重建节点及页面标识，并按内容哈希复用图片资源。

        include_pages 默认无损保留附属页面；详情页目标不接受这些页面，宿主可在用户
        确认后显式传入 False，只粘贴普通树和所需资源，来源及传入片段均不被修改。
        所有新分配标识的节点均从未收藏状态开始，包括附属页及其图节点。
        """
        return self._execute(
            "paste_fragment", self._editor.paste_fragment, parent_id=parent_id, fragment=fragment,
            include_pages=include_pages,
        )

    def copy_nodes(self, node_ids, parent_id: str) -> list[str]:
        """在一个事务中复制并粘贴子树，保留两个步骤的失败与钩子约束。"""

        def action(node_ids, parent_id):
            return self.paste_fragment(parent_id, self.copy_fragment(node_ids))

        return self._execute("copy_nodes", action, node_ids=list(node_ids), parent_id=parent_id)
