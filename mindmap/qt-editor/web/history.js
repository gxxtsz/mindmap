import { editorStateOptionsCtx, transactionOriginMeta } from '@milkdown/kit/core'
import { historyProviderPlugin } from '@milkdown/kit/plugin/history'
import { undo, redo, undoDepth, redoDepth } from '@milkdown/kit/prose/history'
import { Plugin } from '@milkdown/kit/prose/state'

// 其他标签提交的内容形成新的编辑起点。只重置历史插件，保留选区映射、
// Markdown 源文、表格和代码块的编辑器实例。自动保存的本页回显不会走此路径。
export function configureHistory(ctx) {
  ctx.update(editorStateOptionsCtx, previous => options => {
    const configured = previous(options)
    const plugins = configured.plugins.map(plugin => {
      if (plugin !== historyProviderPlugin.plugin()) return plugin
      const field = plugin.spec.state
      return new Plugin({
        ...plugin.spec,
        state: {
          ...field,
          apply(tr, value, before, after) {
            if (tr.getMeta(transactionOriginMeta) === 'host') return field.init(configured, after)
            return field.apply(tr, value, before, after)
          },
        },
      })
    })
    return { ...configured, plugins }
  })
}

export function installHistory(view, host, currentEpoch, busy) {
  let lastEpoch, canUndo, canRedo
  function report(state) {
    const epoch = currentEpoch()
    const backward = undoDepth(state) > 0
    const forward = redoDepth(state) > 0
    if (!epoch || (epoch === lastEpoch && backward === canUndo && forward === canRedo)) return
    lastEpoch = epoch
    canUndo = backward
    canRedo = forward
    host.historyState(epoch, canUndo, canRedo)
  }

  function run(command) {
    if (!view.editable || busy() || view.composing) return
    const change = command === 'undo' ? undo : redo
    if (change(view.state, view.dispatch)) view.focus()
  }
  host.historyCommand.connect((epoch, command) => {
    if (epoch === currentEpoch()) run(command)
  })
  // 即便栈已空也拦住浏览器原生撤销。链接、语言等独立输入框仍按自身规则处理。
  view.dom.addEventListener('keydown', event => {
    if (!event.ctrlKey || event.altKey || event.target.closest('input, textarea')) return
    const key = event.key.toLowerCase()
    if (key !== 'z' && (key !== 'y' || event.shiftKey)) return
    event.preventDefault()
    event.stopPropagation()
    run(key === 'z' && !event.shiftKey ? 'undo' : 'redo')
  }, true)
  return report
}
