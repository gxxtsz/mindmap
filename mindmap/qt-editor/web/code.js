import { commandsCtx } from '@milkdown/kit/core'
import { createCodeBlockCommand, setBlockTypeCommand } from '@milkdown/kit/preset/commonmark'
import { closeHistory } from '@milkdown/kit/prose/history'
import { TextSelection } from '@milkdown/kit/prose/state'

// Python 行注释可能被 Markdown 识别为标题。只容许空白和行首标题标记有差异。
function matchesSource(text, source) {
  const normalize = value => value.replace(/^[ \t]*#{1,6}(?=[ \t]|$)/gm, '').replace(/\s/g, '')
  return normalize(text) === normalize(source)
}

// Markdown 解析会吃掉行首缩进、合并连续空行。只为刚粘贴的纯文本保留原文，
// 不接管粘贴、不改动 Markdown 解析。正文一经编辑，旧文档对应的记录即失效。
function rememberPlainText(view) {
  const pastes = new WeakMap()
  // 捕获阶段取得粘贴起点，默认粘贴处理结束后读取实际插入的终点。
  let start
  view.dom.addEventListener('paste', () => { start = view.state.selection.from }, true)
  view.dom.addEventListener('paste', event => {
    const data = event.clipboardData
    if (!view.editable || !event.defaultPrevented || !data || data.files.length ||
        data.getData('text/html')) return
    const text = data.getData('text/plain').replace(/\r\n?/g, '\n')
    if (!text.includes('\n')) return
    const { doc, selection, schema } = view.state
    const from = Math.max(1, start)
    let to = selection.to
    // 新文档末尾的缩进段有时会自动成为独立代码块，焦点也被 CodeMirror 接管。
    // 把插入点移至块后的空段，接着全选才能选到所有粘贴行。显式代码围栏不受影响。
    if (from === 1 && doc.firstChild.isTextblock && !doc.firstChild.type.spec.code &&
        selection.$to.parent.type === schema.nodes.code_block &&
        to + 2 === doc.content.size - 1 && !doc.lastChild.content.size &&
        matchesSource(doc.textBetween(from, to, '\n'), text)) {
      to = doc.content.size - 1
      view.dispatch(view.state.tr.setSelection(TextSelection.create(doc, to)))
      view.focus()
    }
    pastes.set(doc, { from, to, text })
  })
  return pastes
}

// setBlockType 会逐段转换，并丢弃代码块不能直接接收的 hardbreak 节点。
// 取出相邻文本段落的可见行，用一个事务替换；保留选区两端未选中的正文。
function convert(state, dispatch, attrs, pastes) {
  const { selection, schema, doc } = state
  const range = selection.$from.blockRange(selection.$to)
  if (!range) return false
  const { start, end, parent, startIndex, endIndex } = range
  const type = schema.nodes.code_block
  if (!parent.canReplaceWith(startIndex, endIndex, type)) return false
  let hasCode = false
  for (let index = startIndex; index < endIndex; index++) {
    const block = parent.child(index)
    if (!block.isTextblock) return false
    if (block.type.spec.code) hasCode = true
  }
  const from = selection.empty ? start + 1 : Math.max(start + 1, selection.from)
  const to = selection.empty ? end - 1 : Math.min(end - 1, selection.to)
  // 图片和其他行内对象不能无声地被转成空字符串。
  let hasObject = false
  let text = doc.textBetween(from, to, '\n', node => {
    if (node.type !== schema.nodes.hardbreak) hasObject = true
    return '\n'
  })
  if (hasObject) return false
  // 空行后四格缩进可能被自动解析成独立代码块。只在完整选中这次粘贴、
  // 且原文与选区对应时将其合入，避免改写已有代码块的语言和结构。
  const pasted = pastes.get(doc)
  if (pasted && pasted.from === from && pasted.to === to && matchesSource(text, pasted.text)) {
    text = pasted.text
  } else if (hasCode) return false
  if (!dispatch) return true

  const code = type.create(attrs, text ? schema.text(text) : null)
  const blocks = [code]
  let codeStart = start + 1
  if (from > start + 1) {
    const prefix = parent.child(startIndex).cut(0, from - start - 1)
    blocks.unshift(prefix)
    codeStart += prefix.nodeSize
  }
  if (to < end - 1) blocks.push(parent.child(endIndex - 1).cut(selection.$to.parentOffset))
  const tr = closeHistory(state.tr).replaceWith(start, end, blocks)
  tr.setSelection(TextSelection.create(tr.doc, codeStart + text.length))
  dispatch(tr.scrollIntoView())
  return true
}

// 顶栏、更多菜单和快捷键共用同一操作。正文、标题等其他格式继续走原命令。
export function installCodeBlock(crepe, view) {
  const pastes = rememberPlainText(view)
  const commands = crepe.editor.ctx.get(commandsCtx)
  const setBlockType = commands.get(setBlockTypeCommand.key)
  const codeBlock = attrs => (state, dispatch) =>
    view.editable && convert(state, dispatch, attrs, pastes)
  commands.create(setBlockTypeCommand.key, payload =>
    payload?.nodeType === view.state.schema.nodes.code_block
      ? codeBlock(payload.attrs)
      : setBlockType(payload))
  commands.create(createCodeBlockCommand.key, (language = '') => codeBlock({ language }))
}
