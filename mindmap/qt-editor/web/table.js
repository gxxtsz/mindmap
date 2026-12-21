import { commandsCtx } from '@milkdown/kit/core'
import {
  addColAfterCommand, addColBeforeCommand, addRowAfterCommand, addRowBeforeCommand,
  selectCol, selectRow,
} from '@milkdown/kit/preset/gfm'
import { CellSelection, findTable, selectedRect } from '@milkdown/kit/prose/tables'

// Crepe 先选中相邻行列，再插入并选中新行列。第一次选中就可能卸载原视图，
// 导致最后一步无法定位、删除菜单仍指向原数据。在同一个插入事务里选中
// 新行列，保留原命令的对齐、撤销及只查询可用性时的行为。
function selectInsertedLine(commands) {
  for (const [command, select, edge] of [
    [addColBeforeCommand, selectCol, 'left'], [addColAfterCommand, selectCol, 'right'],
    [addRowBeforeCommand, selectRow, 'top'], [addRowAfterCommand, selectRow, 'bottom'],
  ]) {
    const original = commands.get(command.key)
    commands.create(command.key, payload => (state, dispatch, editor) => {
      const insert = original(payload)
      if (!dispatch || !(state.selection instanceof CellSelection)) {
        return insert(state, dispatch, editor)
      }
      const rect = selectedRect(state)
      const choose = select(rect[edge], rect.tableStart)
      return insert(state, tr => {
        dispatch(choose(tr))
        // 在最右端追加时，新列完全位于原视口之外。仅滚动该表格以显示新列。
        if (edge === 'right' && rect.right === rect.map.width) {
          const wrapper = editor.nodeDOM(rect.tableStart - 1)?.querySelector('.table-wrapper')
          if (wrapper) wrapper.scrollLeft = wrapper.scrollWidth
        }
      }, editor)
    })
  }
}

/**
 * Crepe 选中行列时会重建表格视图。按文档中的表格节点记住横向偏移，
 * 在重新定位行列工具之前恢复它。只调整被重建的容器，不干预光标移动引发
 * 的正常滚动。偏移仅属于本次编辑，既不进入 Markdown，也不延长节点生命周期。
 *
 * @param {import('@milkdown/crepe').Crepe} crepe 管理文档事务及只读状态的编辑器
 * @param {import('@milkdown/kit/prose/view').EditorView} view 当前文档的编辑视图
 * @param {() => number} toolbarHeight 返回固定顶栏实际占用的高度，隐藏时为零
 */
export function installTableLayout(crepe, view, toolbarHeight) {
  selectInsertedLine(crepe.editor.ctx.get(commandsCtx))
  // 插入按钮随旧表格一起移除。保留编辑器焦点，插入后可以立即撤销。
  view.dom.addEventListener('pointerdown', event => {
    if (event.target.closest('.line-handle .add-button')) event.preventDefault()
  }, true)

  const offsets = new WeakMap()
  let menu
  // 只跟踪当前选区的菜单。Crepe 异步挂载并定位拖柄，等菜单有实际宽度后
  // 再避开表格两端和固定顶栏，保持原来的按钮、选区与键盘操作。
  function fitMenu() {
    if (!menu?.offsetWidth) return
    const handle = menu.parentElement
    const block = handle.closest('.milkdown-table-block')
    const anchor = handle.getBoundingClientRect()
    const below = anchor.top < toolbarHeight() + menu.offsetHeight + 12
    if (handle.dataset.role === 'col-drag-handle') {
      const cell = block.querySelector('th.selectedCell')
      if (!cell) return
      const rect = cell.getBoundingClientRect()
      const bounds = block.getBoundingClientRect()
      const left = Math.max(bounds.left, rect.left)
      const right = Math.min(bounds.right, rect.right)
      // 横向滚动到整列不可见时，不再让删除按钮浮在其他列上。
      if (left >= right) {
        handle.dataset.show = menu.dataset.show = 'false'
        return
      }
      const center = (left + right) / 2
      const half = menu.offsetWidth / 2
      const menuCenter = Math.max(bounds.left + half, Math.min(bounds.right - half, center))
      handle.style.left = (center - bounds.left - anchor.width / 2) + 'px'
      menu.style.left = (menuCenter - center + anchor.width / 2) + 'px'
    }
    menu.classList.toggle('below', below)
  }
  const resize = new ResizeObserver(fitMenu)
  addEventListener('scroll', fitMenu)
  view.dom.addEventListener('scroll', event => {
    const wrapper = event.target
    if (!wrapper.matches('.table-wrapper')) return
    const body = wrapper.querySelector('tbody.content-dom')
    if (!body) return
    const pos = view.posAtDOM(body, 0)
    const table = findTable(view.state.doc.resolve(pos))
    if (table) offsets.set(table.node, { wrapper, left: wrapper.scrollLeft })
    fitMenu()
  }, true)
  function restore(table, offset) {
    if (!offset) return
    const wrapper = view.nodeDOM(table.pos)?.querySelector('.table-wrapper')
    if (wrapper) {
      // 增删行列有时只换文档节点并复用容器。此时也要把位置传给新节点，
      // 否则无需再次滚动的下一次操作会丢失偏移。
      if (wrapper !== offset.wrapper) wrapper.scrollLeft = offset.left
      offsets.set(table.node, { wrapper, left: wrapper.scrollLeft })
    }
  }

  crepe.on(listener => listener.stateUpdated((_, state, previous) => {
    const table = findTable(state.selection.$from)
    const before = findTable(previous.selection.$from)
    // 进入和离开表格都可能触发重建。插入行列时节点会更新，但表格起点不变。
    if (before && previous.doc === state.doc && before.pos !== table?.pos) {
      restore(before, offsets.get(before.node))
    }
    if (table) {
      const fallback = before?.pos === table.pos ? offsets.get(before.node) : null
      restore(table, offsets.get(table.node) ?? fallback)
    }
    const selection = state.selection
    const block = table && selection instanceof CellSelection ? view.nodeDOM(table.pos) : null
    const axis = block && selection.isColSelection() ? 'col' : 'row'
    const next = block?.querySelector(`[data-role="${axis}-drag-handle"] .button-group`)
    if (next === menu) return
    resize.disconnect()
    menu = next
    if (menu) {
      resize.observe(block)
      resize.observe(menu)
    }
  }))
}
