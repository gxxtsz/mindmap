import { parserCtx } from '@milkdown/kit/core'
import { closeHistory, undo } from '@milkdown/kit/prose/history'
import { Slice } from '@milkdown/kit/prose/model'
import { Decoration } from '@milkdown/kit/prose/view'

export function imageUploadWidget(pos, spec) {
  const hint = document.createElement('span')
  hint.className = 'image-upload'
  hint.textContent = '正在插入图片…'
  return Decoration.widget(pos, hint, spec)
}

// 图片校验需要一次跨进程往返。若用户已在原光标续写，先在内存中确认这笔输入
// 可以独立撤回，再同步按用户操作顺序重放粘贴和输入，让 Ctrl+Z 先撤掉续写。
function pasteAtSelection(view, before, slice) {
  const current = view.state
  const paste = closeHistory(before.tr).replaceSelection(slice).setMeta('uiEvent', 'paste')
  if (!paste.docChanged || view.composing) return false
  let typed
  if (current.doc !== before.doc || !current.selection.eq(before.selection)) {
    const start = before.selection.$cursor
    const end = current.selection.$cursor
    if (!start || !end || start.pos >= end.pos || !current.doc.resolve(start.pos).sameParent(end)) return false
    typed = current.doc.slice(start.pos, end.pos)
    if (!typed.content.content.every(node => node.isText) || !before.tr.replaceSelection(typed).doc.eq(current.doc))
      return false
    let rollback
    undo(current, tr => { rollback = tr })
    if (!rollback?.doc.eq(before.doc) || !rollback.selection.eq(before.selection)) return false
    view.dispatch(rollback)
  }
  view.dispatch(paste.scrollIntoView())
  const after = closeHistory(view.state.tr)
  view.dispatch(typed ? after.replaceSelection(typed).scrollIntoView() : after)
  return true
}

// 系统剪贴板的 Markdown 和 HTML 仍使用图片标识。额外传递一次复制的随机凭据，
// 由 Qt 宿主按所属导图验证选区中的图片，不向网页开放整个导图的资源表。
export function installImageClipboard(crepe, view, host, imagePattern, setBusy) {
  function rememberImages(event) {
    // 在 ProseMirror 的复制、剪切处理结束后读取实际写入的选区，此时剪切已清空选区。
    const data = event.clipboardData
    const html = data?.getData('text/html')
    if (!html?.includes('mindmap-asset:')) return
    const template = document.createElement('template')
    template.innerHTML = html
    const keys = new Set()
    for (const image of template.content.querySelectorAll('img[src]')) {
      const match = imagePattern.exec(image.getAttribute('src'))
      if (match) keys.add(match[1])
    }
    if (!keys.size) return
    const token = crypto.randomUUID()
    template.content.firstElementChild.dataset.mindmapCopy = token
    data.setData('text/html', template.innerHTML)
    host.copyImages(token, [...keys])
  }
  view.dom.addEventListener('copy', rememberImages)
  view.dom.addEventListener('cut', rememberImages)

  const fallback = view.props.handlePaste
  view.setProps({
    handlePaste(view, event, slice) {
      const data = event.clipboardData
      const before = view.state
      if (!data || !view.editable || before.selection.$from.parent.type.spec.code) return false
      // 有 HTML 时使用编辑器解析好的选区。只有纯文本会在后续被 Crepe 再解析成
      // Markdown，提前检查其图片节点，普通段落或代码里的资源标识无需授权。
      const html = data.getData('text/html')
      const text = data.getData('text/plain')
      if (!html && text.includes('mindmap-asset:')) {
        const parsed = crepe.editor.ctx.get(parserCtx)(text)
        if (parsed?.content) slice = Slice.maxOpen(parsed.content, false)
      }
      const keys = new Set()
      slice.content.descendants(node => {
        if (node.type.name !== 'image' && node.type.name !== 'image-block') return
        const match = imagePattern.exec(node.attrs.src)
        if (match) keys.add(match[1])
      })
      if (!keys.size) return fallback?.(view, event, slice) ?? false
      view.dispatch(closeHistory(before.tr))
      setBusy(true)
      const token = /data-mindmap-copy="([a-f0-9-]+)"/.exec(html)?.[1] ?? ''
      host.pasteImages(token, [...keys], ok => {
        try {
          if (!ok || !view.editable) return
          if (!pasteAtSelection(view, before, slice)) host.imagePasteConflict()
        } finally {
          setBusy(false)
        }
      })
      return true
    },
  })
}
