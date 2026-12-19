"""任务复选框的批量操作和树形联动。所有修改都登记在调用方的实体事务内。"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from .errors import MindMapError
from .graph import NodeGraph
from .node_pages import GRAPH_PAGE_TYPE

if TYPE_CHECKING:
    from .journal import DocumentState, TransactionJournal

TaskCommand = Literal["add", "remove", "check", "uncheck"]


def _target(current: bool | None, command: TaskCommand) -> bool | None:
    """设为待办保留已完成项，批量勾选则忽略没有复选框的普通节点。"""
    if command == "add":
        return False if current is None else current
    if command == "remove" or current is None:
        return None
    return command == "check"


def edit_tasks(state: DocumentState, node_ids: tuple[str, ...], command: TaskCommand,
               graph_owner_id: str | None) -> None:
    """在活动事务内执行一次命令，先校验全部目标，避免无效选区导致部分修改。

    图页只使用所属图记录内的局部标识，按选区一次改写图。树页只沿连续任务向下
    传播勾选命令，遇到普通节点或附页即停止。向上的计算由提交前的统一处理完成。
    """
    if command not in ("add", "remove", "check", "uncheck"):
        raise MindMapError("无效的任务操作")
    nodes = state.document.nodes
    if graph_owner_id is not None:
        owner = nodes.get(graph_owner_id)
        record = owner.extension_pages.get(GRAPH_PAGE_TYPE) if owner else None
        if record is None:
            raise MindMapError("节点图不存在")
        graph = NodeGraph.from_data(record["data"], version=record["version"])
        selected = set(node_ids)
        if selected.difference(node.id for node in graph.nodes):
            raise MindMapError("图节点不存在")
        updated = []
        for node in graph.nodes:
            if node.id in selected:
                value = _target(node.task_checked, command)
                if value is not node.task_checked:
                    node = replace(node, task_checked=value)
            updated.append(node)
        if tuple(updated) != graph.nodes:
            state.set_graph(graph_owner_id, replace(graph, nodes=tuple(updated)).to_record())
        return

    # 对同一深分支内的批量选择复用已校验的父链，避免反复爬到根节点。
    page = state.page_id(node_ids[0])
    verified = set()
    for key in node_ids:
        if key not in nodes or key in state.graph_nodes:
            raise MindMapError("请选择有效的树节点，图节点需指定所属图和局部标识")
        while key not in verified:
            verified.add(key)
            if key not in state.parents:
                if state.root_pages[key] != page:
                    raise MindMapError("不能同时修改不同页面的任务")
                break
            key = state.parents[key]

    pending, visited = list(node_ids), set()
    while pending:
        key = pending.pop()
        if key in visited:
            continue
        visited.add(key)
        node = nodes[key]
        value = _target(node.task_checked, command)
        # 即使父项本来就是空框，取消勾选仍须清掉部分已完成的子项。
        if command in ("check", "uncheck") and node.task_checked is not None:
            pending.extend(node.children)
        if value is not node.task_checked:
            state.edit_node(key).task_checked = value


def refresh_task_parents(journal: TransactionJournal) -> None:
    """在最外层提交前按最终树形结构重算受影响的任务及其连续祖先。

    移动、删除、粘贴等操作也会登记父节点的子列表变化。仅检查日志里的变化和
    相连父链，先收集、后写入，避免遍历时扩充日志。父节点失去最后一个直接
    子任务后保留原状态。反向更新不会再向下传播，因此不会误改兄弟任务。
    """
    state = journal.state
    nodes, parents = state.document.nodes, state.parents
    affected = set()
    for key, old in journal.nodes.items():
        node = nodes.get(key)
        if node is None:
            continue
        if node.task_checked is None:
            if old is None or old.task_checked is None:
                continue
            # 移除待办会切断这一级联动，仍需让原来的直接父任务重新判断。
            key = parents.get(key)
        elif old is not None and old.task_checked is node.task_checked and old.children == node.children:
            continue
        while key is not None and key not in affected and nodes[key].task_checked is not None:
            affected.add(key)
            key = parents.get(key)

    # 非递归地从上往下收集，再逆序处理深树。普通子节点不计入。
    pending = [key for key in affected if parents.get(key) not in affected]
    order = []
    while pending:
        key = pending.pop()
        order.append(key)
        pending.extend(child for child in nodes[key].children if child in affected)
    for key in reversed(order):
        node = nodes[key]
        values = [nodes[child].task_checked for child in node.children if nodes[child].task_checked is not None]
        if values:
            checked = all(values)
            if node.task_checked != checked:
                state.edit_node(key).task_checked = checked
