import { Selection, TextSelection } from '@milkdown/kit/prose/state'

// 浏览器的可见区域包含固定工具栏。让输入、光标导航和恢复选区的滚动
// 计算都从栏底开始，保留 ProseMirror 默认的 5px 边距。
export function installCursorScrolling(view, toolbarHeight) {
  view.setProps({
    scrollThreshold: { get top() { return toolbarHeight() }, right: 0, bottom: 0, left: 0 },
    scrollMargin: { get top() { return toolbarHeight() + 5 }, right: 5, bottom: 5, left: 5 },
  })
}

// 使用文档坐标，避免重新排版、嵌套样式和反向选区使 DOM 偏移失效。
// 图片、整行表格等块选区不跨页面复用，以免续写时覆盖整块内容。
export function textRange(selection) {
  return selection instanceof TextSelection ? [selection.anchor, selection.head] : [-1, -1]
}

// 在离开页面前判断插入点是否还在视口内。重开时 Qt 还在移除加载提示、
// 调整控件尺寸，按第一帧的临时高度判断会误丢文末光标。
export function visibleTextRange(view, top) {
  const { selection } = view.state
  if (selection instanceof TextSelection && view.dom.clientWidth) {
    const caret = view.coordsAtPos(selection.head)
    if (caret.bottom <= top || caret.top >= innerHeight) return [-1, -1]
  }
  return textRange(selection)
}

function select(view, range) {
  if (range && !range.eq(view.state.selection)) {
    view.dispatch(view.state.tr.setSelection(range).setMeta('addToHistory', false))
  }
}

export function selectHeading(view, pos) {
  const { doc } = view.state
  if (doc.nodeAt(pos)?.type.name !== 'heading') return
  select(view, TextSelection.create(doc, pos + 1))
}

/** 首次打开时，先按原视口定位，再恢复有效的文本选区。 */
export function restoreTextRange(view, anchor, head, top) {
  const { doc } = view.state
  const valid = pos => pos >= 0 && pos <= doc.content.size && doc.resolve(pos).parent.inlineContent
  if (valid(anchor) && valid(head)) {
    select(view, TextSelection.create(doc, anchor, head))
    return true
  }
  // 切页期间正文发生变化、旧会话没有选区，或光标已被滚出视口时，
  // 在当前可见区域找一个插入点，不能让下一次输入改到屏幕外的标题。
  const hit = scrollY && view.posAtCoords({ left: innerWidth / 2, top: Math.min(top + 28, innerHeight - 1) })
  const pos = doc.resolve(hit?.pos ?? 0)
  select(view, Selection.findFrom(pos, 1, true) || Selection.findFrom(pos, -1, true))
  return false
}
